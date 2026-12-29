"""농사·요리·납품 콘텐츠의 정적 데이터 로더.

작물과 레시피는 `data/crops.json`, `data/recipes.json`에서 자동으로 불러오므로,
추후 작물·요리를 추가할 때 파이썬 코드를 건드리지 않고 JSON만 편집하면 된다.
"""

from dataclasses import dataclass
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# ── 경제 및 시간 상수 ─────────────────────────────────────────────
CHIPS_PER_SECOND = 1          # 1초 = 1칩 (20분 = 1,200칩, 1시간 = 3,600칩)
CHIP_TO_GOLD_RATE = 10        # 일방향 환전: 10칩 → 1골드(🪙)
NPC_WAIT_SECONDS = 7200       # 유저 거래 없을 시 NPC 정규 대응 대기시간 (2시간)
NPC_BUY_MARKUP = 1.25         # NPC 재료 조달 수수료 (기본가 × 1.25)

STARTING_PLOTS = 2
MAX_PLOTS = 8
LAND_COSTS: dict[int, int] = {
    3: 300,
    4: 700,
    5: 1500,
    6: 3000,
    7: 6000,
    8: 12000,
}

BREED_REROLL_BASE_COST = 40   # 품종 옵션작 1회 기본 비용 (골드)
BREED_LOCK_EXTRA_COST = 60    # 옵션 1개 잠금 시 추가 비용 (골드)
FERTILIZER_CROP_COST = 3      # 저품질/잉여 작물 3개 → 만능 비료 1개
FERTILIZER_YIELD_BONUS = 0.25  # 비료 적용 시 수확량 +25%
FALLOW_MAX_HOURS = 12.0       # 휴작 보너스 최대 충전 시간 (12시간)
FALLOW_MAX_BONUS = 0.40       # 수동 휴작 최대 보너스 (+40%, 자동은 50%인 +20%)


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
    penalty: float
    care_name: str
    care_cost: int
    care_bonus: float


WEATHERS: dict[str, WeatherDef] = {
    "sunny": WeatherDef("sunny", "맑음", "☀️", 0.0, "영양 관수", 10, 0.15),
    "drought": WeatherDef("drought", "가뭄", "🌵", -0.25, "물뿌리개", 12, 0.22),
    "rain": WeatherDef("rain", "폭우", "🌧️", -0.25, "배수로 정비", 12, 0.22),
    "frost": WeatherDef("frost", "서리", "❄️", -0.45, "보온 덮개", 18, 0.30),
}


@dataclass(frozen=True)
class UpgradeDef:
    id: str
    name: str
    tree: str                 # "manual" | "auto" | "kitchen"
    max_level: int
    costs: tuple[int, ...]
    summary: str


FARM_UPGRADES: dict[str, UpgradeDef] = {
    "short_mastery": UpgradeDef(
        id="short_mastery",
        name="단기 작물 숙련",
        tree="manual",
        max_level=5,
        costs=(150, 350, 750, 1500, 3000),
        summary="단기(1~45분) 작물 성장 -6%/Lv · 수확량 +10%/Lv",
    ),
    "breed_floor": UpgradeDef(
        id="breed_floor",
        name="옵션작 저점 보강",
        tree="manual",
        max_level=5,
        costs=(200, 500, 1100, 2200, 4500),
        summary="품종 개량 최소 수치 +10/Lv · Lv.2부터 1옵션 잠금 해금",
    ),
    "weather_expert": UpgradeDef(
        id="weather_expert",
        name="기상 대책 숙련",
        tree="manual",
        max_level=5,
        costs=(180, 420, 900, 1800, 3600),
        summary="수동 날씨 대책 보너스 +5%/Lv · 소모 비용 할인",
    ),
    "auto_harvester": UpgradeDef(
        id="auto_harvester",
        name="자동 수확·재파종",
        tree="auto",
        max_level=5,
        costs=(250, 600, 1300, 2600, 5200),
        summary="수확 후 방치 시 자동 재파종 (대기 8h→6h→4h→2h→0.5h)",
    ),
    "greenhouse": UpgradeDef(
        id="greenhouse",
        name="비닐하우스",
        tree="auto",
        max_level=3,
        costs=(400, 1200, 3200),
        summary="날씨 페널티·버프 모두 무시 · 성장 최대 -20% (유지비 5~10G)",
    ),
    "auto_delivery": UpgradeDef(
        id="auto_delivery",
        name="자동 납품 계약",
        tree="auto",
        max_level=5,
        costs=(220, 550, 1200, 2400, 4800),
        summary="자동 수확 작물 즉시 매도 (보장가 80→100% + 장기 보너스)",
    ),
}

AUTO_HARVEST_DELAY_SECONDS: tuple[int, ...] = (
    0,       # Lv.0: 비활성
    28800,   # Lv.1: 8시간
    21600,   # Lv.2: 6시간
    14400,   # Lv.3: 4시간
    7200,    # Lv.4: 2시간
    1800,    # Lv.5: 30분
)

GREENHOUSE_SPEED_REDUCTION: tuple[float, ...] = (0.0, 0.0, 0.10, 0.20)
GREENHOUSE_UPKEEP: tuple[int, ...] = (0, 5, 8, 10)
AUTO_DELIVERY_FLOOR: tuple[float, ...] = (0.0, 0.80, 0.85, 0.90, 0.95, 1.00)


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
        max_level=3,
        costs=(350, 900, 2200),
        summary="시그니처 의뢰 오답 시 재료/도구 추가 단서 제공",
    ),
    "wholesale_rep": UpgradeDef(
        id="wholesale_rep",
        name="상단 납품 평판",
        tree="kitchen",
        max_level=5,
        costs=(250, 600, 1400, 2800, 5500),
        summary="요리 도매·의뢰 판매가 +6%/Lv",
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
