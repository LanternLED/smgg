"""농사·요리·경매장 콘텐츠의 정적 데이터 로더 및 업그레이드 공식.

작물과 레시피는 `data/crops.json`, `data/recipes.json`에서 자동으로 불러오므로,
추후 작물·요리를 추가할 때 파이썬 코드를 건드리지 않고 JSON만 편집하면 된다.
"""

from dataclasses import dataclass
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# ── 경제 및 시간 상수 ─────────────────────────────────────────────
AUTO_DELETE_SECONDS = 600          # 메시지 자동 회수 (10분)
FARM_AUTO_DELETE_SECONDS = 86400   # 농장 메시지 자동 회수 (24시간)
CHIPS_PER_SECOND = 1          # 1초 = 1칩 (20분 = 1,200칩, 2시간 = 7,200칩)
AUCTION_INSTANT_SECONDS_PER_CHIP = 60  # 출품 매물 즉시정산: 60초당 1칩 (24시간 = 1,440칩)
AUCTION_DURATION_SECONDS = 86400  # 경매장 출품 유지 시간 (24시간)
NOTIFICATION_LOG_LIMIT = 20       # 플레이어별 최근 알림 로그 최대 보관 개수
NPC_WAIT_SECONDS = 7200           # 요리사 재료 NPC 정규 조달 대기시간 (2시간)
NPC_BUY_MARKUP = 1.20         # NPC 작물 구매가: 기본가의 120%
NPC_AUTO_BUY_CHANCE = 0.20    # 전량 자동판매 출품 시 고전 NPC 정가 매입 확률 (20%)
NPC_MANUAL_BUY_CHANCE = 0.50  # 수동 경매장 출품 시 고전 NPC 정가 매입 확률 (50%)

STARTING_PLOTS = 2
BASE_MAX_PLOTS = 100
MAX_PLOTS = BASE_MAX_PLOTS

BUNDLE_SIZE_START_LEVEL = 3
BUNDLE_SIZE_MAX_LEVEL = 100

FRESHNESS_PRICE_MULTIPLIER: dict[str, float] = {
    "fresh": 1.00,
    "wilted": 0.75,
    "ruined": 0.50,
}

BREED_MAX_STAT = 100              # 품종 개량 항목별 최대 수치 (0 → 100)
SEED_POINTS_MANUAL_FRESH = 5      # 수동 신선 수확 시 밭 1칸당 종자 포인트
SEED_POINTS_AUTO_FRESH = 3        # 자동 신선 수확 시 밭 1칸당 종자 포인트
SEED_POINTS_WILTED = 2            # 시든 작물 수확 시 밭 1칸당 종자 포인트
SEED_POINTS_RUINED = 1            # 망한 작물(2차 유예 초과) 수확 시 밭 1칸당 종자 포인트
SEED_POINTS_FERTILIZER = SEED_POINTS_RUINED  # 기존 상수 호환 유지
FERTILIZER_CROP_COST = 3          # 망한 작물 3개 → 만능 비료 1개
FERTILIZER_YIELD_BONUS = 0.25  # 비료 적용 시 수확량 +25%
FALLOW_MAX_HOURS = 12.0       # 휴작 보너스 최대 충전 시간 (12시간)
FALLOW_MAX_BONUS = 0.40       # 수동 휴작 최대 보너스 (+40%, 자동은 50%인 +20%)


def max_plots_for_level(player_level: int) -> int:
    """밭 최대 확장 가능 칸수: 기본 100칸 + 플레이어 레벨."""
    return BASE_MAX_PLOTS + max(0, int(player_level))


def freshness_price_multiplier(freshness: str) -> float:
    """신선도별 기준가 배율 (신선 100% / 시듦 75% / 망함 50%)."""
    return FRESHNESS_PRICE_MULTIPLIER.get(str(freshness), 1.00)


def land_expand_cost(current_plots: int) -> int:
    """밭 1칸 확장 비용: (현재 보유 칸)² × 100G (3칸=400G, 4칸=900G … 100칸=980,100G)."""
    cur = max(1, int(current_plots))
    return (cur * cur) * 100


@dataclass(frozen=True)
class CropDef:
    id: str
    name: str
    emoji: str
    category: str             # "short" | "mid" | "long"
    grow_seconds: int
    seed_cost: int
    base_yield: int
    base_price: int
    tags: tuple[str, ...]
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class WeatherDef:
    id: str
    name: str
    emoji: str
    bonus_category: str       # "short" | "mid" | "long"
    category_label: str


CLASSIC_NPC_BUYERS: tuple[str, ...] = (
    # 동양 고전 주인공
    "홍길동", "성춘향", "심청", "흥부", "전우치", "별주부",
    "손오공", "유비", "제갈량", "임충", "가보옥", "히카루 겐지",
    # 서양 고전 주인공
    "돈키호테", "장발장", "셜록 홈즈", "로빈슨 크루소", "걸리버", "햄릿",
    "로미오", "어린 왕자", "에드몽 당테스", "엘리자베스 베넷", "제이 개츠비", "오디세우스",
)


WEATHERS: dict[str, WeatherDef] = {
    "sunny": WeatherDef("sunny", "맑음", "☀️", "short", "단기"),
    "windy": WeatherDef("windy", "바람", "💨", "mid", "중기"),
    "rain": WeatherDef("rain", "비", "🌧️", "long", "장기"),
}

WEATHER_ORDER: tuple[str, ...] = ("sunny", "windy", "rain")
MASTERY_BY_CATEGORY: dict[str, str] = {
    "short": "short_mastery",
    "mid": "mid_mastery",
    "long": "long_mastery",
}


@dataclass(frozen=True)
class UpgradeDef:
    id: str
    name: str
    tree: str                 # "manual" | "auto" | "market" | "kitchen"
    max_level: int
    base_cost: int
    growth_rate: float        # 지수 비용 계수: round(base_cost * growth_rate ** (effective_lv - min_level))
    summary: str
    min_level: int = 0

    def effective_level(self, raw_level: int) -> int:
        return max(self.min_level, min(self.max_level, int(raw_level)))

    def cost_for_next(self, current_level: int) -> int:
        lv = self.effective_level(current_level)
        if lv >= self.max_level:
            return 0
        steps = lv - self.min_level
        return max(10, int(round(self.base_cost * (self.growth_rate ** steps))))


FARM_UPGRADES: dict[str, UpgradeDef] = {
    # ── 수동 효율 트리 ──
    "short_mastery": UpgradeDef(
        id="short_mastery",
        name="단기 작물 숙련",
        tree="manual",
        max_level=100,
        base_cost=40,
        growth_rate=1.12,
        summary="단기(1~45분) 수확량 +1% · 성장 -0.5%/Lv",
    ),
    "mid_mastery": UpgradeDef(
        id="mid_mastery",
        name="중기 작물 숙련",
        tree="manual",
        max_level=100,
        base_cost=45,
        growth_rate=1.12,
        summary="중기(1~18시간) 수확량 +1% · 성장 -0.5%/Lv",
    ),
    "long_mastery": UpgradeDef(
        id="long_mastery",
        name="장기 작물 숙련",
        tree="manual",
        max_level=100,
        base_cost=50,
        growth_rate=1.12,
        summary="장기(1~3일) 수확량 +1% · 성장 -0.5%/Lv",
    ),
    "breed_boost": UpgradeDef(
        id="breed_boost",
        name="종자 개량 숙련",
        tree="manual",
        max_level=100,
        base_cost=80,
        growth_rate=1.11,
        summary="종자 개량 실패확률 -0.5%/Lv",
    ),
    "weather_expert": UpgradeDef(
        id="weather_expert",
        name="날씨 보너스 강화",
        tree="manual",
        max_level=100,
        base_cost=50,
        growth_rate=1.12,
        summary="날씨 일치 수확 보너스 20% + 0.8%/Lv",
    ),
    # ── 자동화 트리 ──
    "auto_harvester": UpgradeDef(
        id="auto_harvester",
        name="자동 수확·재파종",
        tree="auto",
        max_level=100,
        base_cost=70,
        growth_rate=1.12,
        summary="방치 시 자동 수확·재파종 (대기시간 단축 · ON/OFF)",
    ),
    "greenhouse": UpgradeDef(
        id="greenhouse",
        name="비닐하우스",
        tree="auto",
        max_level=100,
        base_cost=55,
        growth_rate=1.12,
        summary="ON 시 날씨 대신 전 작물 수확량 +0.5%/Lv",
    ),
    "auto_delivery": UpgradeDef(
        id="auto_delivery",
        name="자동 납품 계약",
        tree="auto",
        max_level=100,
        base_cost=50,
        growth_rate=1.12,
        summary="자동 수확 작물 즉시 매도 (보장가 75% + 2%/Lv)",
    ),
    # ── 경매장/유통 ──
    "bundle_size": UpgradeDef(
        id="bundle_size",
        name="경매 묶음 확장",
        tree="market",
        max_level=BUNDLE_SIZE_MAX_LEVEL,
        min_level=BUNDLE_SIZE_START_LEVEL,
        base_cost=55,
        growth_rate=1.12,
        summary="경매장 1회 출품 묶음 +1개/Lv",
    ),
    "auction_slots": UpgradeDef(
        id="auction_slots",
        name="경매 슬롯 확장",
        tree="market",
        max_level=20,
        base_cost=65,
        growth_rate=1.32,
        summary="경매장 동시 출품 슬롯 +1건/Lv",
    ),
}


def auto_harvest_delay_seconds(level: int) -> int:
    """자동 수확·재파종 Lv.1~100 대기시간 (8시간 → 1분)."""
    lv = max(0, min(100, int(level)))
    if lv == 0:
        return 0
    # 지수 감쇠로 Lv.1=28800초(8h) → Lv.100=60초(1m)
    ratio = (60.0 / 28800.0) ** ((lv - 1) / 99.0)
    return max(60, int(round(28800.0 * ratio)))


def weather_match_bonus(level: int) -> float:
    """심는 시점 날씨 일치 수확량 보너스: 기본 +20% + 0.8%/Lv (Lv.100 시 +100%)."""
    lv = max(0, min(100, int(level)))
    return round(0.20 + lv * 0.008, 4)


def greenhouse_yield_bonus(level: int) -> float:
    """비닐하우스 ON 시 전 작물 수확량 보너스: 0% + 0.5%/Lv (Lv.100 시 +50%)."""
    lv = max(0, min(100, int(level)))
    return round(lv * 0.005, 4)


def auction_bundle_capacity(level: int) -> int:
    """경매장 1묶음당 최대 출품 개수 (Lv.3 시작 3개, 1레벨당 +1개, 최대 100개)."""
    return max(BUNDLE_SIZE_START_LEVEL, min(BUNDLE_SIZE_MAX_LEVEL, int(level)))


def auction_slot_capacity(level: int) -> int:
    """경매장 동시 등록 가능 매물 건수 (기본 2건 + 1/Lv, 최대 22건)."""
    lv = max(0, min(20, int(level)))
    return 2 + lv


@dataclass(frozen=True)
class ToolDef:
    id: str
    name: str
    emoji: str
    unlock_cost: int
    aliases: tuple[str, ...]


COOKING_TOOLS: dict[str, ToolDef] = {
    "pan": ToolDef("pan", "팬", "🍳", 0, ("팬", "프라이팬", "볶기", "굽기", "부치기")),
    "pot": ToolDef("pot", "냄비", "🍲", 0, ("냄비", "끓이기", "조리기")),
    "cauldron": ToolDef("cauldron", "솥", "🫕", 0, ("솥", "가마솥", "삶기", "찌기")),
    "board": ToolDef("board", "도마", "🔪", 400, ("도마", "칼", "무침", "생식", "썰기")),
    "oven": ToolDef("oven", "오븐", "🔥", 1200, ("오븐", "화덕", "베이킹")),
}

DEFAULT_UNLOCKED_TOOLS: tuple[str, ...] = ("pan", "pot", "cauldron")

KITCHEN_UPGRADES: dict[str, UpgradeDef] = {
    "hint_master": UpgradeDef(
        id="hint_master",
        name="미각 감별사",
        tree="kitchen",
        max_level=10,
        base_cost=100,
        growth_rate=1.45,
        summary="시그니처 의뢰 오답 시 재료/도구 정밀 단서 강화",
    ),
    "wholesale_rep": UpgradeDef(
        id="wholesale_rep",
        name="상단 납품 평판",
        tree="kitchen",
        max_level=100,
        base_cost=50,
        growth_rate=1.12,
        summary="요리 도매·의뢰 판매가 +2%/Lv",
    ),
}


@dataclass(frozen=True)
class SignatureRecipe:
    id: str
    name: str
    steps: tuple[tuple[str, str], ...]
    multiplier: float
    hint: str


@dataclass(frozen=True)
class StandardRecipe:
    id: str
    name: str
    required_tool: str
    min_ingredients: int
    required_tags: tuple[str, ...]
    multiplier: float


def load_crops(path: Path | None = None) -> tuple[dict[str, CropDef], tuple[str, ...]]:
    """data/crops.json에서 작물 목록을 읽어 검증 후 반환한다."""
    target = path or (DATA_DIR / "crops.json")
    raw_list = json.loads(target.read_text(encoding="utf-8"))
    crops: dict[str, CropDef] = {}
    order: list[str] = []
    for item in raw_list:
        cid = str(item["id"])
        if cid in crops:
            raise ValueError(f"중복된 작물 id: {cid}")
        category = str(item["category"])
        if category not in {"short", "mid", "long"}:
            raise ValueError(f"지원하지 않는 작물 카테고리({cid}): {category}")
        crops[cid] = CropDef(
            id=cid,
            name=str(item["name"]),
            emoji=str(item["emoji"]),
            category=category,
            grow_seconds=int(item["grow_seconds"]),
            seed_cost=int(item["seed_cost"]),
            base_yield=int(item["base_yield"]),
            base_price=int(item["base_price"]),
            tags=tuple(str(t) for t in item.get("tags", [])),
            aliases=tuple(str(a) for a in item.get("aliases", [item["name"]])),
        )
        order.append(cid)
    return crops, tuple(order)


def load_recipes(
    crops: dict[str, CropDef],
    path: Path | None = None,
) -> tuple[dict[str, SignatureRecipe], tuple[StandardRecipe, ...]]:
    """data/recipes.json에서 시그니처·정형 레시피를 읽어 참조 무결성을 검증한다."""
    target = path or (DATA_DIR / "recipes.json")
    raw = json.loads(target.read_text(encoding="utf-8"))

    signatures: dict[str, SignatureRecipe] = {}
    for item in raw.get("signature", []):
        rid = str(item["id"])
        if rid in signatures:
            raise ValueError(f"중복된 시그니처 레시피 id: {rid}")
        steps_list: list[tuple[str, str]] = []
        for crop_id, tool_id in item["steps"]:
            if crop_id not in crops:
                raise ValueError(f"레시피 {rid}에 알 수 없는 작물 id: {crop_id}")
            if tool_id not in COOKING_TOOLS:
                raise ValueError(f"레시피 {rid}에 알 수 없는 도구 id: {tool_id}")
            steps_list.append((str(crop_id), str(tool_id)))
        signatures[rid] = SignatureRecipe(
            id=rid,
            name=str(item["name"]),
            steps=tuple(steps_list),
            multiplier=float(item["multiplier"]),
            hint=str(item.get("hint", "")),
        )

    standards: list[StandardRecipe] = []
    for item in raw.get("standard", []):
        tool_id = str(item["required_tool"])
        if tool_id not in COOKING_TOOLS:
            raise ValueError(f"정형 레시피 {item['id']}에 알 수 없는 도구 id: {tool_id}")
        standards.append(
            StandardRecipe(
                id=str(item["id"]),
                name=str(item["name"]),
                required_tool=tool_id,
                min_ingredients=int(item["min_ingredients"]),
                required_tags=tuple(str(t) for t in item.get("required_tags", [])),
                multiplier=float(item["multiplier"]),
            )
        )
    return signatures, tuple(standards)


CROPS, CROP_ORDER = load_crops()
SIGNATURE_RECIPES, STANDARD_RECIPES = load_recipes(CROPS)


def format_duration(seconds: int | float) -> str:
    """초 단위 시간을 한국어 축약 표기로 변환한다."""
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}초"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, rem = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}일")
    if hours:
        parts.append(f"{hours}시간")
    if minutes and days == 0:
        parts.append(f"{minutes}분")
    if not parts:
        return f"{rem}초"
    return " ".join(parts)
