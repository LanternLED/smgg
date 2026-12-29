"""농사 순수 로직: 날씨, 휴작 보너스, RPG 품종 옵션작, 타임스탬프 기반 수확·자동화 정산."""

from dataclasses import dataclass
from datetime import date
import hashlib
import math
import random

from farm_data import (
    AUTO_DELIVERY_FLOOR,
    AUTO_HARVEST_DELAY_SECONDS,
    BREED_LOCK_EXTRA_COST,
    BREED_REROLL_BASE_COST,
    CHIPS_PER_SECOND,
    CROPS,
    FALLOW_MAX_BONUS,
    FALLOW_MAX_HOURS,
    FERTILIZER_YIELD_BONUS,
    GREENHOUSE_SPEED_REDUCTION,
    GREENHOUSE_UPKEEP,
    WEATHERS,
    WeatherDef,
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
    """옵션작 저점 보강 레벨에 따른 최소 수치 하한선 (0 → 10 → ... → 55)."""
    lv = max(0, min(5, int(breed_floor_lv)))
    if lv == 0:
        return 5
    return min(60, 5 + lv * 10)


def breed_reroll_cost(locked_stat: str | None) -> int:
    return BREED_REROLL_BASE_COST + (BREED_LOCK_EXTRA_COST if locked_stat else 0)


def roll_breed_stats(
    breed_floor_lv: int,
    current_stats: dict[str, int] | None = None,
    locked_stat: str | None = None,
    rng: random.Random | None = None,
) -> dict[str, int]:
    """RPG 장비 옵션작 스타일로 맛·튼튼함·양 3개 옵션을 리롤한다."""
    r = rng or random.Random()
    floor = breed_min_floor(breed_floor_lv)
    base = current_stats or {"taste": 20, "hardy": 20, "yield_stat": 20}
    result: dict[str, int] = {}
    for key in ("taste", "hardy", "yield_stat"):
        if locked_stat == key and breed_floor_lv >= 2:
            result[key] = int(base.get(key, floor))
        else:
            # 고등급(90+)은 희귀하게 나오도록 살짝 하향 편향된 분포 적용
            raw = min(r.randint(floor, 100), r.randint(floor, 100))
            if r.random() < 0.12 + breed_floor_lv * 0.02:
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


def calc_effective_grow_seconds(
    crop_id: str,
    upgrades: dict[str, int],
) -> int:
    """단기 숙련 및 비닐하우스 업그레이드를 반영한 실제 성장 시간(초)."""
    crop = CROPS[crop_id]
    mult = 1.0
    if crop.category == "short":
        short_lv = max(0, min(5, int(upgrades.get("short_mastery", 0))))
        mult -= short_lv * 0.06
    gh_lv = max(0, min(3, int(upgrades.get("greenhouse", 0))))
    mult -= GREENHOUSE_SPEED_REDUCTION[gh_lv]
    return max(30, int(round(crop.grow_seconds * max(0.4, mult))))


@dataclass
class HarvestOutcome:
    crop_id: str
    qty: int
    quality: int               # 맛/신선도 (1~150, 휴작 보너스 시 100 초과 가능)
    gold_earned: int           # 자동 납품 시 즉시 획득 골드 (수동 수확은 0, 인벤토리 지급)
    upkeep_paid: int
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
    auto_delivery_streak: int = 0,
) -> HarvestOutcome:
    """단일 수확 시 수확량·품질(맛)·특수옵션·자동매도 골드를 계산한다."""
    crop = CROPS[crop_id]
    taste = int(breed_stats.get("taste", 20))
    hardy = int(breed_stats.get("hardy", 20))
    yield_stat = int(breed_stats.get("yield_stat", 20))

    gh_lv = max(0, min(3, int(upgrades.get("greenhouse", 0))))
    short_lv = max(0, min(5, int(upgrades.get("short_mastery", 0))))
    weather_lv = max(0, min(5, int(upgrades.get("weather_expert", 0))))
    auto_del_lv = max(0, min(5, int(upgrades.get("auto_delivery", 0))))

    yield_mult = 1.0 + (yield_stat / 100.0) * 0.50
    if crop.category == "short":
        yield_mult += short_lv * 0.10
    if fertilized:
        yield_mult += FERTILIZER_YIELD_BONUS

    # 날씨 적용 (비닐하우스가 있으면 날씨 페널티/버프 모두 무시)
    weather_mult = 1.0
    upkeep = 0
    if gh_lv > 0:
        upkeep = GREENHOUSE_UPKEEP[gh_lv]
    else:
        if weather_cared and not is_auto:
            weather_mult += weather.care_bonus + weather_lv * 0.05
        elif weather.penalty < 0:
            # 튼튼함 옵션으로 재해 페널티 최대 60% 경감
            mitigation = 1.0 - (hardy / 100.0) * 0.60
            weather_mult += weather.penalty * mitigation

    # 휴작 보너스: 품종 한계를 넘는 품질 + 수확량 보정
    yield_mult += fallow_bonus * 0.5
    quality = int(round(taste + fallow_bonus * 100))
    special_trait: str | None = None
    if fallow_bonus >= 0.30:
        special_trait = "대지의 축복 (특상)"
    elif fallow_bonus >= 0.15:
        special_trait = "휴작 숙성"

    qty = max(1, int(round(crop.base_yield * max(0.3, yield_mult * weather_mult))))

    gold_earned = 0
    if is_auto and auto_del_lv > 0:
        floor_rate = AUTO_DELIVERY_FLOOR[auto_del_lv]
        streak_bonus = min(0.15, max(0, auto_delivery_streak) * 0.01)
        quality_mult = 1.0 + (quality / 100.0) * 0.35
        unit_price = crop.base_price * (floor_rate + streak_bonus) * quality_mult
        gold_earned = max(1, int(round(qty * unit_price)))

    return HarvestOutcome(
        crop_id=crop_id,
        qty=qty,
        quality=quality,
        gold_earned=gold_earned,
        upkeep_paid=upkeep,
        special_trait=special_trait,
    )


@dataclass
class AutoSettleSummary:
    cycles_completed: int
    crops_harvested: dict[str, tuple[int, int]]   # crop_id -> (qty, avg_quality)
    gold_delta: int                                # 자동 납품 수익 - 씨앗/유지비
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
    auto_lv = max(0, min(5, int(upgrades.get("auto_harvester", 0))))
    if auto_lv == 0 or crop_id is None or ready_at is None:
        return AutoSettleSummary(0, {}, 0, planted_at, ready_at, crop_id, None, 0.0)

    delay = AUTO_HARVEST_DELAY_SECONDS[auto_lv]
    if now_ts < ready_at + delay:
        return AutoSettleSummary(0, {}, 0, planted_at, ready_at, crop_id, None, 0.0)

    crop = CROPS[crop_id]
    grow_sec = calc_effective_grow_seconds(crop_id, upgrades)
    auto_del_lv = max(0, min(5, int(upgrades.get("auto_delivery", 0))))
    gh_lv = max(0, min(3, int(upgrades.get("greenhouse", 0))))
    upkeep = GREENHOUSE_UPKEEP[gh_lv]

    cycles = 0
    gold = wallet_gold
    gold_delta = 0
    total_qty = 0
    quality_sum = 0
    cursor_ready = ready_at
    cur_crop: str | None = crop_id
    cur_planted: float | None = planted_at
    cur_ready: float | None = ready_at
    fallow_since: float | None = None
    fallow_bonus = 0.0

    while cycles < max_cycles and now_ts >= cursor_ready + delay:
        # 자동 휴작 보너스 (대기 시간 기준 50% 적용)
        cycle_fallow = calc_fallow_bonus(delay, is_manual=False) if cycles > 0 else 0.0
        outcome = compute_harvest(
            crop_id,
            breed_stats=breed_stats,
            upgrades=upgrades,
            weather=weather,
            weather_cared=False,
            fertilized=False,
            fallow_bonus=cycle_fallow,
            is_auto=True,
            auto_delivery_streak=auto_delivery_streak,
        )
        cycles += 1
        gold += outcome.gold_earned - outcome.upkeep_paid
        gold_delta += outcome.gold_earned - outcome.upkeep_paid
        if auto_del_lv == 0:
            total_qty += outcome.qty
            quality_sum += outcome.quality * outcome.qty

        replant_time = cursor_ready + delay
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
            # 골드 부족 시 재파종 중단 → 휴작 전환
            cur_crop = None
            cur_planted = None
            cur_ready = None
            fallow_since = replant_time
            fallow_bonus = 0.0
            break

    harvested: dict[str, tuple[int, int]] = {}
    if total_qty > 0:
        harvested[crop_id] = (total_qty, int(round(quality_sum / total_qty)))

    return AutoSettleSummary(
        cycles_completed=cycles,
        crops_harvested=harvested,
        gold_delta=gold_delta,
        new_planted_at=cur_planted,
        new_ready_at=cur_ready,
        new_crop_id=cur_crop,
        new_fallow_since=fallow_since,
        new_fallow_bonus=fallow_bonus,
    )
