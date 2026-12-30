"""요리 파서, 3단 판정(시그니처/정형/괴식), 숫자야구식 의뢰 추리 엔진."""

from dataclasses import dataclass
import re

from farm_data import (
    COOKING_TOOLS,
    CROPS,
    SIGNATURE_RECIPES,
    STANDARD_RECIPES,
    SignatureRecipe,
)

# ── 키워드 역색인 (긴 별칭 우선 매칭) ─────────────────────────────
_CROP_ALIAS_MAP: dict[str, str] = {}
for _cid, _cdef in CROPS.items():
    for _alias in _cdef.aliases:
        _CROP_ALIAS_MAP[_alias] = _cid

_TOOL_ALIAS_MAP: dict[str, str] = {}
for _tid, _tdef in COOKING_TOOLS.items():
    for _alias in _tdef.aliases:
        _TOOL_ALIAS_MAP[_alias] = _tid

_CROP_ALIASES_SORTED = sorted(_CROP_ALIAS_MAP.keys(), key=len, reverse=True)
_TOOL_ALIASES_SORTED = sorted(_TOOL_ALIAS_MAP.keys(), key=len, reverse=True)


def _match_token(token: str) -> tuple[str | None, str | None]:
    """단어 하나에서 (crop_id, tool_id)를 추출한다. 조사 등이 붙어도 앞/부분 매칭 지원."""
    clean = re.sub(r"[^가-힣a-zA-Z0-9]", "", token)
    if not clean:
        return None, None

    crop_id: str | None = None
    tool_id: str | None = None

    for alias in _CROP_ALIASES_SORTED:
        if clean == alias or clean.startswith(alias):
            crop_id = _CROP_ALIAS_MAP[alias]
            break

    if crop_id is None:
        for alias in _TOOL_ALIASES_SORTED:
            if clean == alias or clean.startswith(alias) or alias in clean:
                tool_id = _TOOL_ALIAS_MAP[alias]
                break

    return crop_id, tool_id


def parse_cooking_input(text: str) -> list[tuple[str, str]] | None:
    """자연어·단어 나열 입력을 [(crop_id, tool_id), ...] 리스트로 파싱한다.

    지원 예시:
    - `감자 솥 당근 솥 밀가루 팬` → [(potato, cauldron), (carrot, cauldron), (wheat, pan)]
    - `감자 당근 양배추 솥` → [(potato, cauldron), (carrot, cauldron), (cabbage, cauldron)]
    - `감자랑 당근 냄비에 끓여` → [(potato, pot), (carrot, pot)]
    """
    tokens = [tok for tok in re.split(r"[\s,+/→>]+", text.strip()) if tok]
    if not tokens:
        return None

    steps: list[tuple[str, str]] = []
    pending_crops: list[str] = []
    last_tool: str | None = None

    for tok in tokens:
        crop_id, tool_id = _match_token(tok)
        if crop_id is not None:
            pending_crops.append(crop_id)
        elif tool_id is not None:
            last_tool = tool_id
            if pending_crops:
                for cid in pending_crops:
                    steps.append((cid, tool_id))
                pending_crops.clear()

    # 재료 뒤에 도구가 없고 이전에 지정된 도구가 있으면 적용
    if pending_crops and last_tool is not None:
        for cid in pending_crops:
            steps.append((cid, last_tool))
        pending_crops.clear()

    if not steps or pending_crops:
        return None
    if len(steps) > 6:
        return None
    return steps


@dataclass(frozen=True)
class MastermindHint:
    exact_match: bool
    strikes: int              # 위치 + 재료 + 도구 모두 일치
    balls: int                # 재료는 맞지만 위치나 도구가 다름
    crop_matches: int         # 포함된 정답 재료 수 (순서 무관)
    tool_matches: int         # 정답에 포함된 도구 일치 수
    length_diff: int          # 시도 재료 수 - 정답 재료 수

    def format_short(self, hint_level: int = 0) -> str:
        if self.exact_match:
            return "🎯 **완벽 일치! 시그니처 레시피 성공!**"
        parts = [f"⚾ `{self.strikes}S {self.balls}B`"]
        if self.length_diff > 0:
            parts.append(f"재료 {self.length_diff}개 많음")
        elif self.length_diff < 0:
            parts.append(f"재료 {-self.length_diff}개 부족")
        else:
            parts.append("재료 개수 ⭕")
        if hint_level >= 1:
            parts.append(f"정답 재료 {self.crop_matches}개 포함")
        if hint_level >= 2:
            parts.append(f"도구 {self.tool_matches}개 일치")
        return " · ".join(parts)


def evaluate_mastermind_hint(
    attempt_steps: list[tuple[str, str]],
    target_steps: tuple[tuple[str, str], ...],
) -> MastermindHint:
    """시그니처 의뢰에 대한 숫자야구(S/B) 판정을 계산한다."""
    if tuple(attempt_steps) == target_steps:
        return MastermindHint(
            exact_match=True,
            strikes=len(target_steps),
            balls=0,
            crop_matches=len(target_steps),
            tool_matches=len(target_steps),
            length_diff=0,
        )

    strikes = 0
    rem_attempt_crops: list[str] = []
    rem_target_crops: list[str] = []

    min_len = min(len(attempt_steps), len(target_steps))
    for i in range(min_len):
        if attempt_steps[i] == target_steps[i]:
            strikes += 1
        else:
            rem_attempt_crops.append(attempt_steps[i][0])
            rem_target_crops.append(target_steps[i][0])

    if len(attempt_steps) > min_len:
        rem_attempt_crops.extend(s[0] for s in attempt_steps[min_len:])
    if len(target_steps) > min_len:
        rem_target_crops.extend(s[0] for s in target_steps[min_len:])

    balls = 0
    target_pool = list(rem_target_crops)
    for cid in rem_attempt_crops:
        if cid in target_pool:
            balls += 1
            target_pool.remove(cid)

    # 전체 재료/도구 일치 수 (미각 감별사 업글용)
    all_target_crops = [s[0] for s in target_steps]
    crop_matches = 0
    for cid, _ in attempt_steps:
        if cid in all_target_crops:
            crop_matches += 1
            all_target_crops.remove(cid)

    all_target_tools = [s[1] for s in target_steps]
    tool_matches = 0
    for _, tid in attempt_steps:
        if tid in all_target_tools:
            tool_matches += 1
            all_target_tools.remove(tid)

    return MastermindHint(
        exact_match=False,
        strikes=strikes,
        balls=balls,
        crop_matches=crop_matches,
        tool_matches=tool_matches,
        length_diff=len(attempt_steps) - len(target_steps),
    )


@dataclass(frozen=True)
class CookingResult:
    tier: str                 # "signature" | "standard" | "weird"
    dish_id: str
    dish_name: str
    emoji: str
    base_value: int
    quality: int
    commission_hint: MastermindHint | None = None
    commission_cleared: bool = False


def evaluate_cooking(
    steps: list[tuple[str, str]],
    ingredient_qualities: dict[str, int],
    *,
    active_commission: SignatureRecipe | None = None,
    wholesale_rep_lv: int = 0,
) -> CookingResult:
    """재료+도구 시퀀스를 3단 분류(시그니처 / 정형 / 괴식)로 판정한다."""
    step_tuple = tuple(steps)
    raw_cost = sum(CROPS[cid].base_price for cid, _ in steps)
    avg_quality = int(
        round(sum(ingredient_qualities.get(cid, 0) for cid, _ in steps) / len(steps))
    )
    quality_mult = 1.0 + (avg_quality / 100.0) * 0.40
    rep_mult = 1.0 + max(0, min(100, wholesale_rep_lv)) * 0.02

    hint: MastermindHint | None = None
    cleared = False
    if active_commission is not None:
        hint = evaluate_mastermind_hint(steps, active_commission.steps)
        cleared = hint.exact_match

    # 1. 시그니처 판정 (순서 + 재료 + 재료별 도구 모두 일치)
    for recipe in SIGNATURE_RECIPES.values():
        if recipe.steps == step_tuple:
            val = max(1, int(round(raw_cost * recipe.multiplier * quality_mult * rep_mult)))
            return CookingResult(
                tier="signature",
                dish_id=recipe.id,
                dish_name=recipe.name,
                emoji="⭐",
                base_value=val,
                quality=avg_quality,
                commission_hint=hint,
                commission_cleared=cleared,
            )

    # 2. 정형(일반) 요리 판정 (재료 태그 + 조리방식 1개 일치, 순서 무관)
    used_tools = {tid for _, tid in steps}
    all_tags: set[str] = set()
    for cid, _ in steps:
        all_tags.update(CROPS[cid].tags)

    for std in STANDARD_RECIPES:
        if (
            std.required_tool in used_tools
            and len(steps) >= std.min_ingredients
            and all(tag in all_tags for tag in std.required_tags)
        ):
            val = max(1, int(round(raw_cost * std.multiplier * quality_mult * rep_mult)))
            return CookingResult(
                tier="standard",
                dish_id=std.id,
                dish_name=std.name,
                emoji="🍽️",
                base_value=val,
                quality=avg_quality,
                commission_hint=hint,
                commission_cleared=cleared,
            )

    # 3. 괴식 (넣은 재료의 맛·신선도 기반, 간편요리(1.7x 기준)의 절반 가치 = 0.85x)
    weird_val = max(1, int(round(raw_cost * 0.85 * quality_mult * rep_mult)))
    main_crop = CROPS[steps[0][0]].name
    main_tool = COOKING_TOOLS[steps[-1][1]].name
    return CookingResult(
        tier="weird",
        dish_id=f"weird_{steps[0][0]}_{steps[-1][1]}",
        dish_name=f"수상한 {main_crop} {main_tool} 괴식",
        emoji="🧪",
        base_value=weird_val,
        quality=avg_quality,
        commission_hint=hint,
        commission_cleared=cleared,
    )
