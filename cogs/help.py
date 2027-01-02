"""도움말 디스코드 Cog.

명령어:
- `손목걸고 도움` (별칭: `도움말`, `help`): 자동 삭제되는 버튼 메시지를 띄우고,
  클릭 시 호출자 권한(일반/관리자)에 맞는 Ephemeral 도움말을 표시한다.
"""

from dataclasses import dataclass
import logging

import discord
from discord.ext import commands

from utils import ADMIN_USER_ID, CHIP_BUY_RATE, CHIP_SELL_COST

logger = logging.getLogger(__name__)

DEFAULT_PREFIX = "손목걸고 "
LAUNCHER_TIMEOUT_SECONDS = 30
HELP_VIEW_TIMEOUT_SECONDS = 180
DICTIONARY_SOURCE_NOTICE = (
    "단어사전 및 타자연습 예문 출처: 국립국어원 표준국어대사전 (2025년 5월 기준)"
)


@dataclass(frozen=True)
class CommandEntry:
    usage: str
    description: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class HelpCategory:
    key: str
    label: str
    emoji: str
    summary: str
    color: int
    entries: tuple[CommandEntry, ...]
    note: str = ""
    admin_only: bool = False


HELP_CATEGORIES: tuple[HelpCategory, ...] = (
    HelpCategory(
        key="basic",
        label="기본 · 닉넴빵 · 경제",
        emoji="💰",
        summary="출석·내정보, 닉넴빵 점수 관리·공격, 칩 구매/판매",
        color=0x3498DB,
        entries=(
            CommandEntry(
                usage="내정보",
                aliases=("출석",),
                description="내 레벨·경험치·보유 칩·부스터 확인 (일일 부스터 수령)",
            ),
            CommandEntry(
                usage="남의정보 <@유저>",
                description="다른 유저의 레벨·보유 칩·부스터 확인",
            ),
            CommandEntry(
                usage="가입",
                description="닉넴빵 장부에 합류 (일일 부스터 수령)",
            ),
            CommandEntry(
                usage="탈퇴",
                description="닉넴빵 장부에서 제외",
            ),
            CommandEntry(
                usage="점수확인",
                description="활성화된 전체 유저의 현재 점수(시간)와 음수 복구 시각 조회",
            ),
            CommandEntry(
                usage="점수변동 <@유저> <변동값> [...]",
                description="지정한 유저들의 점수를 증감 (여러 쌍 연속 입력 가능)",
            ),
            CommandEntry(
                usage="공격 <@유저> <점수>",
                description="내 점수를 소모해 상대 점수를 절반(점수 // 2)만큼 감소",
            ),
            CommandEntry(
                usage="칩구매 [시간]",
                description=f"보유 시간으로 칩 구매 (1시간 → {CHIP_BUY_RATE:,}칩, 생략 시 전액)",
            ),
            CommandEntry(
                usage="칩판매 [칩]",
                description=f"보유 칩으로 시간 구매 ({CHIP_SELL_COST:,}칩 → 1시간, 생략 시 전액)",
            ),
            CommandEntry(
                usage="리딤 [코드]",
                aliases=("리딤코드", "쿠폰", "redeem"),
                description="관리자가 발급한 리딤 코드를 입력해 재화 수령 (코드 생략 시 버튼 입력)",
            ),
            CommandEntry(
                usage="도움",
                aliases=("도움말", "help"),
                description="카테고리별 명령어 도움말 열기",
            ),
        ),
        note="매일 첫 활동 시 일일 부스터와 추가 부스터 미니슬롯 티켓이 지급됩니다.",
    ),
    HelpCategory(
        key="casino",
        label="카지노 (블랙잭 · 슬롯 · 마작)",
        emoji="🎰",
        summary="블랙잭, 3×5 슬롯, 6×5 빅슬롯, 1인 마작",
        color=0xE74C3C,
        entries=(
            CommandEntry(
                usage="블랙잭 [베팅칩]",
                description="딜러와 블랙잭 대결 (기본 500칩, 1~500칩 / 히트·스탠드·더블다운)",
            ),
            CommandEntry(
                usage="블랙잭판엎기",
                description="블랙잭 8덱 카드를 새로 준비해 섞기",
            ),
            CommandEntry(
                usage="슬롯",
                description="3×5 슬롯머신 (1,000칩 베팅, 쿨타임 10분 / 당첨금의 5% 부스터 환급)",
            ),
            CommandEntry(
                usage="빅슬롯",
                description="6×5 대형 슬롯머신 (3,600칩 베팅, 쿨타임 1분 / 당첨금의 5% 부스터 환급)",
            ),
            CommandEntry(
                usage="마작",
                description="1인 마작 도전 (20종 패, 쯔모·리치·안깡 / 역만·헤아림역만 달성 시 보상)",
            ),
        ),
        note="슬롯·블랙잭은 칩이 마이너스(빚)가 되어도 플레이할 수 있습니다.",
    ),
    HelpCategory(
        key="study",
        label="퀴즈 · 타자 · 필사",
        emoji="📝",
        summary="단어 퀴즈, 무한퀴즈, 타자연습, 작품 필사, 세션 탈출",
        color=0x9B59B6,
        entries=(
            CommandEntry(
                usage="퀴즈",
                description="국어사전 단어 퀴즈 1문제 풀이",
            ),
            CommandEntry(
                usage="무한퀴즈",
                description="연속 정답 스트릭에 따라 난이도·보상이 오르는 무한 퀴즈",
            ),
            CommandEntry(
                usage="타자연습",
                aliases=("타자",),
                description="국어사전 예문 1문장 타자연습 (삽입된 특수기호 제외 입력)",
            ),
            CommandEntry(
                usage="무한타자",
                aliases=("무한타자연습",),
                description="연속 타자연습 (20문장·사이클 완주 보너스 지급)",
            ),
            CommandEntry(
                usage="필사 [작품명]",
                description="등록된 작품을 문장별로 필사 (진행도 자동 저장·이어하기, 완주 보상)",
            ),
            CommandEntry(
                usage="탈출",
                description="진행 중인 무한퀴즈·무한타자·필사·요리 모드 즉시 종료",
            ),
        ),
        note=(
            "타자연습·필사는 복사 붙여넣기 방지를 위해 삽입된 특수기호를 빼고 입력하세요.\n"
            f"{DICTIONARY_SOURCE_NOTICE}"
        ),
    ),
    HelpCategory(
        key="farm_kitchen",
        label="농장 · 주방",
        emoji="🌾",
        summary="농장 경작·종자개량, 농사상점·자동판매, 주방 요리·의뢰·조달",
        color=0x2ECC71,
        entries=(
            CommandEntry(
                usage="농장",
                aliases=("농사",),
                description="밭 현황 확인, 심기·수확·비료·종자 개량·칩 가속·알림·자동수확/비닐하우스 전환",
            ),
            CommandEntry(
                usage="농사상점",
                aliases=("농장상점",),
                description="밭 확장(100+레벨), 업그레이드, 경매장 출품·전량 자동판매, 망한 작물 비료 제작",
            ),
            CommandEntry(
                usage="주방",
                description="시그니처 의뢰(레시피 추리), 보유 재료·요리 도매, 접두사 없는 요리 모드",
            ),
            CommandEntry(
                usage="요리상점",
                description="조리도구 해금, 주방 업그레이드, 경매장 우선 구매 / NPC 조달",
            ),
        ),
        note="주방의 요리 모드에서는 접두사 없이 바로 `감자 솥 당근 솥`처럼 입력할 수 있습니다.",
    ),
    HelpCategory(
        key="admin",
        label="관리자 전용",
        emoji="🛠️",
        summary="출석일 시간여행, 필사 작품 관리, 리딤 코드 발급·관리 (관리자 전용)",
        color=0xF39C12,
        entries=(
            CommandEntry(
                usage="시간여행",
                description="관리자의 마지막 출석일을 하루 전으로 되돌리고 칩(2,000 + 레벨) 차감",
            ),
            CommandEntry(
                usage="리딤관리",
                aliases=("리딤목록",),
                description="나만 보기(Ephemeral) 패널로 리딤 코드 목록 조회·생성 모달·삭제·정리",
            ),
            CommandEntry(
                usage="리딤생성 <코드> <재화> <수량> [유효시간] [개수]",
                aliases=("쿠폰생성",),
                description="리딤 코드 즉시 발급 (유효시간·개수 미설정 시 무제한)",
            ),
            CommandEntry(
                usage="리딤삭제 <코드>",
                aliases=("쿠폰삭제",),
                description="발급된 리딤 코드 즉시 삭제",
            ),
            CommandEntry(
                usage="내용추가",
                description="필사용 새 작품 등록 또는 기존 작품에 문장 연속 추가 세션 시작",
            ),
            CommandEntry(
                usage="수정",
                description="내용추가 세션 진행 중 직전에 저장한 문장 삭제 및 재입력 안내",
            ),
        ),
        note="내용추가 세션 종료에도 `손목걸고 탈출`을 사용합니다.",
        admin_only=True,
    ),
)

_CATEGORY_MAP: dict[str, HelpCategory] = {cat.key: cat for cat in HELP_CATEGORIES}


def is_admin_user(user_id: int) -> bool:
    return user_id == ADMIN_USER_ID


def get_visible_categories(is_admin: bool) -> tuple[HelpCategory, ...]:
    if is_admin:
        return HELP_CATEGORIES
    return tuple(cat for cat in HELP_CATEGORIES if not cat.admin_only)


def _format_entry(entry: CommandEntry, prefix: str) -> str:
    alias_text = f" (별칭: {', '.join(f'`{a}`' for a in entry.aliases)})" if entry.aliases else ""
    return f"• `{prefix}{entry.usage}`{alias_text}\n  {entry.description}"


def build_help_embed(
    category_key: str,
    *,
    is_admin: bool,
    prefix: str = DEFAULT_PREFIX,
) -> discord.Embed:
    """선택한 카테고리의 도움말 임베드를 생성한다.

    일반 유저가 관리자 전용 카테고리를 요청하더라도 목차로 안전하게 폴백한다.
    """
    visible_categories = get_visible_categories(is_admin)
    visible_keys = {cat.key for cat in visible_categories}

    if category_key == "overview" or category_key not in visible_keys:
        title = "📖 손목걸고 도움말 (관리자)" if is_admin else "📖 손목걸고 도움말"
        embed = discord.Embed(
            title=title,
            description=(
                f"모든 명령어는 **`{prefix}`** 접두사로 시작합니다.\n"
                "아래 드롭다운에서 카테고리를 선택하면 명령어별 상세 사용법을 확인할 수 있습니다."
            ),
            color=0x5865F2,
        )
        for cat in visible_categories:
            cmd_names = " · ".join(f"`{entry.usage.split()[0]}`" for entry in cat.entries)
            embed.add_field(
                name=f"{cat.emoji} {cat.label}",
                value=f"{cat.summary}\n{cmd_names}",
                inline=False,
            )
        footer_text = (
            f"관리자 전용 명령어 포함\n{DICTIONARY_SOURCE_NOTICE}"
            if is_admin
            else DICTIONARY_SOURCE_NOTICE
        )
        embed.set_footer(text=footer_text)
        return embed

    category = _CATEGORY_MAP[category_key]
    title_suffix = " (관리자)" if is_admin and category.admin_only else ""
    embed = discord.Embed(
        title=f"{category.emoji} {category.label}{title_suffix}",
        description=category.summary,
        color=category.color,
    )

    lines = [_format_entry(entry, prefix) for entry in category.entries]
    # Discord embed field value limit(1024자)을 안전하게 지키기 위해 청크 분할
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 1000 and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)

    for idx, chunk in enumerate(chunks):
        field_name = "명령어 목록" if idx == 0 else "명령어 목록 (계속)"
        embed.add_field(name=field_name, value=chunk, inline=False)

    if category.note:
        embed.add_field(name="💡 참고", value=category.note, inline=False)

    return embed


class HelpCategorySelect(discord.ui.Select):
    def __init__(
        self,
        *,
        is_admin: bool,
        prefix: str = DEFAULT_PREFIX,
        selected_key: str = "overview",
    ) -> None:
        self.is_admin = is_admin
        self.prefix = prefix
        options: list[discord.SelectOption] = [
            discord.SelectOption(
                label="한눈에 보기 (목차)",
                value="overview",
                emoji="📋",
                description="전체 카테고리 요약 및 명령어 목록",
                default=(selected_key == "overview"),
            )
        ]
        for cat in get_visible_categories(is_admin):
            options.append(
                discord.SelectOption(
                    label=cat.label,
                    value=cat.key,
                    emoji=cat.emoji,
                    description=cat.summary[:100],
                    default=(selected_key == cat.key),
                )
            )
        super().__init__(
            placeholder="카테고리를 선택하세요",
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        actual_is_admin = is_admin_user(interaction.user.id)
        selected_key = self.values[0]
        if selected_key == "admin" and not actual_is_admin:
            selected_key = "overview"

        for opt in self.options:
            opt.default = opt.value == selected_key

        embed = build_help_embed(
            selected_key,
            is_admin=actual_is_admin,
            prefix=self.prefix,
        )
        await interaction.response.edit_message(embed=embed, view=self.view)


class HelpView(discord.ui.View):
    def __init__(
        self,
        *,
        is_admin: bool,
        prefix: str = DEFAULT_PREFIX,
        selected_key: str = "overview",
    ) -> None:
        super().__init__(timeout=HELP_VIEW_TIMEOUT_SECONDS)
        self.is_admin = is_admin
        self.prefix = prefix
        self.interaction: discord.Interaction | None = None
        self.add_item(
            HelpCategorySelect(is_admin=is_admin, prefix=prefix, selected_key=selected_key)
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        if self.interaction is not None:
            try:
                await self.interaction.edit_original_response(view=self)
            except (discord.NotFound, discord.HTTPException):
                pass
        self.stop()


class HelpLauncherView(discord.ui.View):
    """접두사 명령어 응답으로 잠시 노출되는 Ephemeral 도움말 열기 버튼 뷰."""

    def __init__(self, author_id: int, prefix: str = DEFAULT_PREFIX) -> None:
        super().__init__(timeout=LAUNCHER_TIMEOUT_SECONDS)
        self.author_id = author_id
        self.prefix = prefix
        self.message: discord.Message | None = None

    async def _delete_launcher(self, fallback_message: discord.Message | None = None) -> None:
        target = self.message or fallback_message
        if target is None:
            return
        self.message = None
        try:
            await target.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("도움말 안내 메시지 삭제에 실패했습니다 (author_id=%s)", self.author_id)

    async def on_timeout(self) -> None:
        await self._delete_launcher()
        self.stop()

    @discord.ui.button(label="📖 도움말 열기", style=discord.ButtonStyle.primary)
    async def open_help(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        is_admin = is_admin_user(interaction.user.id)
        help_view = HelpView(is_admin=is_admin, prefix=self.prefix)
        embed = build_help_embed("overview", is_admin=is_admin, prefix=self.prefix)
        await interaction.response.send_message(embed=embed, view=help_view, ephemeral=True)
        help_view.interaction = interaction

        if interaction.user.id == self.author_id:
            await self._delete_launcher(interaction.message)
            self.stop()


class HelpCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="도움", aliases=["도움말", "help", "Help", "HELP"])
    async def help_cmd(self, ctx: commands.Context) -> None:
        prefix = str(ctx.prefix or DEFAULT_PREFIX)
        view = HelpLauncherView(author_id=ctx.author.id, prefix=prefix)
        message = await ctx.send(
            f"📖 {ctx.author.mention} 아래 버튼으로 도움말을 열어주세요.",
            view=view,
        )
        view.message = message


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(HelpCog(bot))
