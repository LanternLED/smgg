"""농사 순수 로직: 날씨, 휴작 보너스, 강인함(2단계 시듦/유찰 보호), RPG 옵션작, 자동 정산."""

from dataclasses import dataclass
from datetime import date
import hashlib
import math
import random

from farm_data import (
    BREED_LOCK_EXTRA_COST,
    BREED_REROLL_BASE_COST,
    CHIPS_PER_SECOND,
    CROPS,
    FALLOW_MAX_BONUS,
    FALLOW_MAX_HOURS,
    FERTILIZER_YIELD_BONUS,
    WEATHERS,
    WeatherDef,
    auto_harvest_delay_seconds,
    greenhouse_speed_reduction,
    greenhouse_upkeep,
)


def get_daily_weather(day: date) -> WeatherDef:
    """날짜 기준으로 서버 전체가 공유하는 결정론적 오늘의 날씨를 반환한다."""
    digest = hashlib.sha256(f"smgg-weather-{day.isoformat()}".encode("utf-8")).digest()
    roll = digest[0] % 100
    if roll < 50:
        return WEATHERS["sunny"]
    if roll < 70:
        return WEATHERS["drought"]
    if roll < 90:
        return WEATHERS["rain"]
    return WEATHERS["frost"]


def calc_chip_speedup_cost(remaining_seconds: float) -> int:
    """남은 시간을 단축하는 데 필요한 칩 수량 (1초 = 1칩)."""
    if remaining_seconds <= 0:
        return 0
    return max(1, math.ceil(remaining_seconds) * CHIPS_PER_SECOND)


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


def breed_min_floor(breed_floor_lv: int) -> int:
    """옵션작 저점 보강 Lv.0~18에 따른 최소 수치 하한선 (5 → 95)."""
    lv = max(0, min(18, int(breed_floor_lv)))
    return min(95, 5 + lv * 5)


def breed_reroll_cost(locked_stat: str | None) -> int:
    return BREED_REROLL_BASE_COST + (BREED_LOCK_EXTRA_COST if locked_stat else 0)


def roll_breed_stats(
    breed_floor_lv: int,
    current_stats: dict[str, int] | None = None,
    locked_stat: str | None = None,
    rng: random.Random | None = None,
) -> dict[str, int]:
    """RPG 장비 옵션작 스타일로 맛·강인함·양 3개 옵션을 리롤한다."""
    r = rng or random.Random()
    floor = breed_min_floor(breed_floor_lv)
    base = current_stats or {"taste": 20, "hardy": 20, "yield_stat": 20}
    result: dict[str, int] = {}
    for key in ("taste", "hardy", "yield_stat"):
        if locked_stat == key and breed_floor_lv >= 2:
            result[key] = int(base.get(key, floor))
        else:
            raw = min(r.randint(floor, 100), r.randint(floor, 100))
            if r.random() < 0.12 + min(0.30, breed_floor_lv * 0.015):
                raw = max(raw, r.randint(max(floor, 75), 100))
            result[key] = max(floor, min(100, raw))
    return result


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
    - 'wilted': 1차 유예 초과 ~ 2차 유예 이내 (시든 작물)
    - 'fertilizer': 2차 유예 초과 (비료용으로만 회수)
    """
    overdue = now_ts - ready_at
    if overdue <= 0:
        return "fresh"
    grace = calc_hardy_grace_seconds(grow_seconds, hardy)
    if overdue <= grace:
        return "fresh"
    if overdue <= grace * 2.0:
        return "wilted"
    return "fertilizer"


def calc_auction_unsold_rate(hardy: int) -> float:
    """24시간 경매장 유찰 시 기준가 보호율: 강인함 0 → 50%, 강인함 100 → 100%."""
    h = max(0, min(100, int(hardy)))
    return round(0.50 + 0.50 * (h / 100.0), 4)


def calc_effective_grow_seconds(
    crop_id: str,
    upgrades: dict[str, int],
) -> int:
    """단기 숙련(Lv.100, 최대 -50%) 및 비닐하우스(Lv.10, 최대 -40%)를 반영한 성장 시간(초)."""
    crop = CROPS[crop_id]
    mult = 1.0
    if crop.category == "short":
        short_lv = max(0, min(100, int(upgrades.get("short_mastery", 0))))
        # Lv.100에서 최대 -50%
        mult -= min(0.50, short_lv * 0.005)
    gh_lv = max(0, min(10, int(upgrades.get("greenhouse", 0))))
    mult -= greenhouse_speed_reduction(gh_lv)
    return max(20, int(round(crop.grow_seconds * max(0.30, mult))))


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


def compute_harvest(
    crop_id: str,
    *,
    breed_stats: dict[str, int],
    upgrades: dict[str, int],
    weather: WeatherDef,
    weather_cared: bool,
    fertilized: bool,
    fallow_bonus: float,
    is_auto: bool,
    spoil_stage: str = "fresh",
    auto_delivery_streak: int = 0,
) -> HarvestOutcome:
    """단일 수확 시 수확량·품질·강인함·시듦 단계·비료 회수를 계산한다."""
    crop = CROPS[crop_id]
    taste = int(breed_stats.get("taste", 20))
    hardy = int(breed_stats.get("hardy", 20))
    yield_stat = int(breed_stats.get("yield_stat", 20))

    gh_lv = max(0, min(10, int(upgrades.get("greenhouse", 0))))
    short_lv = max(0, min(100, int(upgrades.get("short_mastery", 0))))
    weather_lv = max(0, min(100, int(upgrades.get("weather_expert", 0))))
    auto_del_lv = max(0, min(100, int(upgrades.get("auto_delivery", 0))))

    upkeep = greenhouse_upkeep(gh_lv) if gh_lv > 0 else 0

    # 2차 유예 초과: 작물은 비료용으로만 회수
    if spoil_stage == "fertilizer":
        return HarvestOutcome(
            crop_id=crop_id,
            qty=0,
            quality=0,
            hardy=0,
            gold_earned=0,
            upkeep_paid=upkeep,
            fertilizer_gained=1 + (1 if crop.category == "long" else 0),
            spoil_stage="fertilizer",
            special_trait="과숙 → 비료 회수",
        )

    yield_mult = 1.0 + (yield_stat / 100.0) * 0.50
    if crop.category == "short":
        yield_mult += short_lv * 0.04
    if fertilized:
        yield_mult += FERTILIZER_YIELD_BONUS

    weather_mult = 1.0
    if gh_lv == 0:
        if weather_cared and not is_auto:
            weather_mult += weather.care_bonus + weather_lv * 0.025
        elif weather.penalty < 0:
            mitigation = 1.0 - (hardy / 100.0) * 0.60
            weather_mult += weather.penalty * mitigation

    yield_mult += fallow_bonus * 0.5
    quality = int(round(taste + fallow_bonus * 100))
    special_trait: str | None = None
    if fallow_bonus >= 0.30:
        special_trait = "대지의 축복 (특상)"
    elif fallow_bonus >= 0.15:
        special_trait = "휴작 숙성"

    qty = max(1, int(round(crop.base_yield * max(0.3, yield_mult * weather_mult))))

    # 1차 유예 초과: 시든 작물 (수확량 60%, 품질·강인함 절반)
    effective_hardy = hardy
    if spoil_stage == "wilted":
        qty = max(1, int(round(qty * 0.60)))
        quality = max(1, quality // 2)
        effective_hardy = hardy // 2
        special_trait = "시든 작물"

    gold_earned = 0
    if is_auto and auto_del_lv > 0:
        base_rate = 0.75 + auto_del_lv * 0.02
        streak_bonus = min(0.15, max(0, auto_delivery_streak) * 0.01)
        quality_mult = 1.0 + (quality / 100.0) * 0.35
        unit_price = crop.base_price * (base_rate + streak_bonus) * quality_mult
        gold_earned = max(1, int(round(qty * unit_price)))

    return HarvestOutcome(
        crop_id=crop_id,
        qty=qty,
        quality=quality,
        hardy=effective_hardy,
        gold_earned=gold_earned,
        upkeep_paid=upkeep,
        fertilizer_gained=0,
        spoil_stage=spoil_stage,
        special_trait=special_trait,
    )


@dataclass
class AutoSettleSummary:
    cycles_completed: int
    crops_harvested: dict[str, tuple[int, int, int]]  # crop_id -> (qty, avg_quality, avg_hardy)
    gold_delta: int
    fertilizer_gained: int
    new_planted_at: float | None
    new_ready_at: float | None
    new_crop_id: str | None
    new_fallow_since: float | None
    new_fallow_bonus: float


def settle_plot_auto(
    *,
    crop_id: str | None,
    planted_at: float | None,
    ready_at: float | None,
    breed_stats: dict[str, int],
    upgrades: dict[str, int],
    weather: WeatherDef,
    now_ts: float,
    wallet_gold: int,
    auto_delivery_streak: int = 0,
    max_cycles: int = 24,
) -> AutoSettleSummary:
    """타임스탬프 기반으로 자동 수확·재파종 사이클을 지연 정산한다."""
    auto_lv = max(0, min(20, int(upgrades.get("auto_harvester", 0))))
    if auto_lv == 0 or crop_id is None or ready_at is None:
        return AutoSettleSummary(0, {}, 0, 0, planted_at, ready_at, crop_id, None, 0.0)

    delay = auto_harvest_delay_seconds(auto_lv)
    if now_ts < ready_at + delay:
        return AutoSettleSummary(0, {}, 0, 0, planted_at, ready_at, crop_id, None, 0.0)

    crop = CROPS[crop_id]
    grow_sec = calc_effective_grow_seconds(crop_id, upgrades)
    auto_del_lv = max(0, min(100, int(upgrades.get("auto_delivery", 0))))
    gh_lv = max(0, min(10, int(upgrades.get("greenhouse", 0))))
    upkeep = greenhouse_upkeep(gh_lv)
    hardy = int(breed_stats.get("hardy", 20))

    cycles = 0
    gold = wallet_gold
    gold_delta = 0
    total_qty = 0
    quality_sum = 0
    hardy_sum = 0
    fert_gain = 0
    cursor_ready = ready_at
    cur_crop: str | None = crop_id
    cur_planted: float | None = planted_at
    cur_ready: float | None = ready_at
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
            weather=weather,
            weather_cared=False,
            fertilized=False,
            fallow_bonus=cycle_fallow,
            is_auto=True,
            spoil_stage=spoil,
            auto_delivery_streak=auto_delivery_streak,
        )
        cycles += 1
        gold += outcome.gold_earned - outcome.upkeep_paid
        gold_delta += outcome.gold_earned - outcome.upkeep_paid
        fert_gain += outcome.fertilizer_gained
        if auto_del_lv == 0 and outcome.qty > 0:
            total_qty += outcome.qty
            quality_sum += outcome.quality * outcome.qty
            hardy_sum += outcome.hardy * outcome.qty

        replant_time = harvest_time
        if gold >= crop.seed_cost + upkeep:
            gold -= crop.seed_cost
            gold_delta -= crop.seed_cost
            cur_crop = crop_id
            cur_planted = replant_time
            cur_ready = replant_time + grow_sec
            cursor_ready = cur_ready
            fallow_since = None
            fallow_bonus = calc_fallow_bonus(delay, is_manual=False)
        else:
            cur_crop = None
            cur_planted = None
            cur_ready = None
            fallow_since = replant_time
            fallow_bonus = 0.0
            break

    harvested: dict[str, tuple[int, int, int]] = {}
    if total_qty > 0:
        harvested[crop_id] = (
            total_qty,
            int(round(quality_sum / total_qty)),
            int(round(hardy_sum / total_qty)),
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
    )
