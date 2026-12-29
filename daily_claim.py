"""일일 부스터 [얻기] 버튼과 티켓제 미니슬롯.

흐름
1. 명령의 응답이나 게임 결과가 나온 뒤 send_daily_notice()가 안내 메시지를 보낸다
   (1분 뒤 자동 삭제). 메시지에는 한 번만 누를 수 있는 [얻기] 버튼이 붙는다.
2. [얻기]를 누르면 미니슬롯 세션이 열린다. 첫 판은 수동(당기기)으로 굴리고,
   이후 남은 티켓은 자동 버튼 하나로만 소진한다.
3. 자동을 멈추면(또는 끝나면) 다시 켤 수 없다. 남은 티켓은 DB에 보관된다.
4. 3분 동안 아무 조작이 없으면 세션 메시지를 삭제한다.

자동 티켓은 최소 TICKET_BASE_REWARD를 지급하며, 배당을 더한 보상은
TICKET_MAX_REWARD를 넘지 않는다. 수동 판의 황금 과일 보상에는 이 상한을 적용하지 않는다.
"""
import asyncio
import logging
import random
import time

import discord

from slot_assets import (
    GOLDEN_ICON,
    ROLL_ICONS,
    SLOT_IDLE,
    SLOT_ROLLING,
    STOP_ICONS,
)
from utils import (
    async_load_scores, format_booster_gain, update_user, _coerce_int,
)

logger = logging.getLogger(__name__)

# ── 조정용 상수 ─────────────────────────────────────────────────
NOTICE_SECONDS = 60          # 일일 부스터 안내(+[얻기]) 메시지 유지 시간
IDLE_SECONDS = 180           # 미니슬롯 세션 방치 시 삭제까지의 시간
TICKET_BASE_REWARD = 500     # 미당첨이어도 받는 기본 부스터
TICKET_MAX_REWARD = 1000     # 자동 티켓 한 장의 최대 부스터
GOLDEN_FRUIT_CHANCE = 0.01   # 수동 판에서만 심볼당 황금 과일 확률
GOLDEN_FRUIT_PRIZE = 777     # 황금 과일 1개당 추가 배당(배수 적용 전)

# 연출 시간. 감속 애니메이션(칸별 GIF 중 가장 긴 것)은 끝까지 보여야 하므로 줄이지 않는다.
ROLL_SECONDS = 1.9           # 수동 판: 전체 회전(slot_rolling) 노출 시간
AUTO_ROLL_SECONDS = 1.0      # 자동 판: 전체 회전 노출 시간 (직전 화면을 초기화하는 용도)
DECEL_SECONDS = 2.0          # 감속 애니메이션 노출 시간 (수동·자동 공통)

SYMBOL_WEIGHTS = {
    'cake': 4,
    'cookie': 6,
    'bread': 8,
    'watermelon': 10,
    'apple': 12,
    'carrot': 14,
    'baked_potato': 16,
    'potato': 18,
    'poison': 3,
}

CATEGORY = {
    'cake': 'dessert', 'cookie': 'dessert', 'bread': 'dessert',
    'watermelon': 'fruit', 'apple': 'fruit', 'carrot': 'fruit',
    'baked_potato': 'potato', 'potato': 'potato', 'poison': 'potato',
}

TRIPLE_PRIZE = {
    'cake': 1000, 'cookie': 900, 'bread': 800, 'watermelon': 700,
    'apple': 600, 'carrot': 500, 'baked_potato': 400, 'potato': 300,
}
CATEGORY_TRIPLE_PRIZE = {'dessert': 900, 'fruit': 700, 'potato': 500}
PAIR_PRIZE = {
    'cake': 400, 'cookie': 350, 'bread': 300, 'watermelon': 250,
    'apple': 200, 'carrot': 150, 'baked_potato': 100, 'potato': 50,
}


def calculate_prize(slot_values: list[str]) -> int:
    """심볼 3개의 배당(배수 적용 전). 당첨이 아니면 0."""
    categories = [CATEGORY[s] for s in slot_values]
    if slot_values.count(slot_values[0]) == 3:
        return TRIPLE_PRIZE.get(slot_values[0], 0)
    if len(set(categories)) == 1 and len(set(slot_values)) == 3:
        return CATEGORY_TRIPLE_PRIZE[categories[0]]
    if len(set(categories)) == 1:
        for symbol, prize in PAIR_PRIZE.items():
            if slot_values.count(symbol) == 2:
                return prize
    return 0


MAX_AUTO_PRIZE = max(
    calculate_prize([first, second, third])
    for first, first_weight in SYMBOL_WEIGHTS.items() if first_weight > 0
    for second, second_weight in SYMBOL_WEIGHTS.items() if second_weight > 0
    for third, third_weight in SYMBOL_WEIGHTS.items() if third_weight > 0
)
TICKET_PRIZE_MULTIPLIER = (
    (TICKET_MAX_REWARD - TICKET_BASE_REWARD) / MAX_AUTO_PRIZE
)


def ticket_reward(prize: int, *, automatic: bool = True) -> int:
    """배당을 부스터 지급액으로 환산한다. 자동 판에만 최대 지급량을 적용한다."""
    reward = TICKET_BASE_REWARD + int(prize * TICKET_PRIZE_MULTIPLIER)
    return min(TICKET_MAX_REWARD, reward) if automatic else reward


class MiniSlotSession(discord.ui.View):
    """티켓제 미니슬롯 세션. 첫 판 수동, 이후 자동 버튼 하나."""

    def __init__(self, user_id: str, tickets: int):
        super().__init__(timeout=None)
        self.user_id = str(user_id)
        self.tickets_at_start = tickets
        self.tickets_remaining = tickets
        self.message: discord.Message | None = None
        self.result_message: discord.Message | None = None
        self.running = False
        self.manual_done = False
        self.auto_started = False
        self.auto_stop = False
        self.finished = False
        # 자동 진행이 끝났을 때 마지막 판을 정지 이모지로 보여주기 위한 값
        self.final_icons: list[str] | None = None
        self._last_active = time.monotonic()
        self._idle_task: asyncio.Task | None = None

        self.pull_button: discord.ui.Button = discord.ui.Button(label="당기기", style=discord.ButtonStyle.primary)
        self.pull_button.callback = self.on_pull  # type: ignore[method-assign]
        self.auto_button: discord.ui.Button = discord.ui.Button(label="자동", style=discord.ButtonStyle.secondary)
        self.auto_button.callback = self.on_auto  # type: ignore[method-assign]
        self.add_item(self.pull_button)

    # ── 수명 관리 ────────────────────────────────────────────────
    def _touch(self) -> None:
        self._last_active = time.monotonic()

    async def start(self, channel) -> None:
        self.message = await channel.send(
            SLOT_IDLE * 3,
            view=self,
        )
        self._idle_task = asyncio.create_task(self._watch_idle())

    async def _watch_idle(self) -> None:
        try:
            while not self.finished:
                idle_for = time.monotonic() - self._last_active
                if not self.running and idle_for >= IDLE_SECONDS:
                    break
                wait = 5.0 if self.running else max(1.0, IDLE_SECONDS - idle_for)
                await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return
        await self._delete()

    async def _delete(self) -> None:
        self.finished = True
        self.stop()
        if self.message is None:
            return
        try:
            await self.message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("미니슬롯 세션 삭제 실패 (user_id=%s)", self.user_id)
        if self.result_message is not None:
            try:
                await self.result_message.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException:
                logger.exception("미니슬롯 결과 삭제 실패 (user_id=%s)", self.user_id)

    async def _is_owner(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) == self.user_id:
            return True
        await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
        return False

    # ── 한 판 ───────────────────────────────────────────────────
    async def _spin(self, *, manual: bool):
        """한 판을 굴리고 정산한다. 티켓이 없으면 None, 있으면 (보상, 남은 티켓).

        결과를 먼저 뽑고 연출한 뒤, 연출이 끝나면 한 트랜잭션으로 티켓 차감과 지급을
        한 번에 처리한다. (연출 도중 오류가 나도 티켓은 사라지지 않는다.)
        """
        assert self.message is not None

        symbols = list(SYMBOL_WEIGHTS.keys())
        weights = list(SYMBOL_WEIGHTS.values())
        slot_values = random.choices(symbols, weights=weights, k=3)
        rolled = [ROLL_ICONS[s][i] for i, s in enumerate(slot_values)]

        # 수동·자동 모두 회전 -> 감속 순서로 보여준다. (회전 edit이 직전 화면의 이모지를
        # 초기화해야 같은 심볼이 연속으로 나와도 감속 GIF가 다시 재생된다.)
        await self.message.edit(content=SLOT_ROLLING * 3, view=self)
        await asyncio.sleep(ROLL_SECONDS if manual else AUTO_ROLL_SECONDS)

        await self.message.edit(content="".join(rolled), view=self)
        await asyncio.sleep(DECEL_SECONDS)

        prize = calculate_prize(slot_values)
        won = prize > 0
        icons = [STOP_ICONS[s][0 if won else 1] for s in slot_values]
        note = ""
        if won and slot_values.count(slot_values[0]) == 3:
            note = "**잭팟!!!** "

        if manual:
            golden_hit = False
            for i in range(3):
                kind = GOLDEN_ICON.get(slot_values[i])
                if kind is not None and random.random() < GOLDEN_FRUIT_CHANCE:
                    slot_values[i] = kind[0]
                    icons[i] = kind[1]
                    prize += GOLDEN_FRUIT_PRIZE
                    golden_hit = True

            await self.message.edit(content="".join(icons), view=self)
            if golden_hit:
                await asyncio.sleep(1.4)
                for i in range(3):
                    for kind in GOLDEN_ICON.values():
                        if slot_values[i] == kind[0]:
                            icons[i] = kind[2]
                note += "**황금 과일!** "
                await self.message.edit(content="".join(icons), view=self)
            self.final_icons = None
        else:
            # 판마다 정지 이모지로 바꾸지 않고 감속 화면에서 곧바로 다음 판으로 넘어간다.
            # 마지막 판의 정지 화면은 자동 진행이 끝날 때 한 번만 표시한다. (on_auto 참고)
            self.final_icons = icons

        reward = ticket_reward(prize, automatic=not manual)

        def settle(user_scores):
            tickets = _coerce_int(user_scores.get("slot_ticket"), 0)
            if tickets <= 0:
                return None
            user_scores["slot_ticket"] = tickets - 1
            user_scores["booster"] = _coerce_int(user_scores.get("booster"), 0) + reward
            return tickets - 1

        user_scores, left = await update_user(self.user_id, settle)
        if left is None:
            return None
        self.tickets_remaining = left
        result_content = (
            f"{note}부스터 **+{reward:,}** (보유: {user_scores['booster']:,})"
        )
        if self.result_message is None:
            self.result_message = await self.message.channel.send(result_content)
        else:
            await self.result_message.edit(content=result_content)
        return reward, left

    # ── 버튼 ────────────────────────────────────────────────────
    async def on_pull(self, interaction: discord.Interaction) -> None:
        if not await self._is_owner(interaction):
            return
        if self.running or self.manual_done:
            await interaction.response.defer()
            return
        self.running = True
        self.manual_done = True
        self._touch()
        self.remove_item(self.pull_button)
        await interaction.response.edit_message(view=self)
        left = 0
        try:
            result = await self._spin(manual=True)
            if result is not None:
                left = result[1]
        except discord.NotFound:
            self.finished = True
            self.stop()
            return
        except discord.HTTPException:
            logger.exception("미니슬롯 수동 판 진행 오류 (user_id=%s)", self.user_id)
        finally:
            self.running = False
            self._touch()

        if left > 0:
            self.auto_button.label = f"자동 ({left:,})"
            self.add_item(self.auto_button)
        try:
            assert self.message is not None
            await self.message.edit(view=self)
        except discord.HTTPException:
            logger.exception("미니슬롯 자동 버튼 표시 오류 (user_id=%s)", self.user_id)

    async def on_auto(self, interaction: discord.Interaction) -> None:
        if not await self._is_owner(interaction):
            return
        if self.running:
            # 자동 진행 중 다시 누르면 중지 요청
            self.auto_stop = True
            await interaction.response.defer()
            return
        if self.auto_started:
            await interaction.response.defer()
            return

        self.auto_started = True
        self.running = True
        self.auto_stop = False
        self._touch()
        self.auto_button.label = "중지"
        self.auto_button.style = discord.ButtonStyle.danger
        await interaction.response.edit_message(view=self)
        try:
            while not self.auto_stop:
                result = await self._spin(manual=False)
                self._touch()
                if result is None or result[1] <= 0:
                    break
        except discord.NotFound:
            self.finished = True
            self.stop()
            return
        except discord.HTTPException:
            logger.exception("미니슬롯 자동 진행 오류 (user_id=%s)", self.user_id)
        finally:
            self.running = False
            self._touch()

        # 멈춘 경우 남은 티켓 수를 표시하되, 자동 진행은 다시 시작할 수 없다.
        if self.auto_stop and self.tickets_remaining > 0:
            self.auto_button.label = f"자동 ({self.tickets_remaining:,})"
            self.auto_button.style = discord.ButtonStyle.secondary
            self.auto_button.disabled = True
        else:
            self.remove_item(self.auto_button)
        try:
            assert self.message is not None
            if self.final_icons is not None:
                await self.message.edit(content="".join(self.final_icons), view=self)
                self.final_icons = None
            else:
                await self.message.edit(view=self)
        except discord.HTTPException:
            logger.exception("미니슬롯 종료 처리 오류 (user_id=%s)", self.user_id)


class DailyClaimView(discord.ui.View):
    """일일 부스터 안내 메시지에 붙는 1회용 [얻기] 버튼."""

    def __init__(self, user_id: str):
        super().__init__(timeout=NOTICE_SECONDS)
        self.user_id = str(user_id)
        self.claimed = False

    @discord.ui.button(label="얻기", style=discord.ButtonStyle.success)
    async def claim(self, interaction: discord.Interaction, _button: discord.ui.Button):
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
            return
        if self.claimed:
            await interaction.response.defer()
            return
        self.claimed = True
        self.remove_item(_button)
        self.stop()
        # 3초 안에 먼저 응답(defer)한 뒤 안내 메시지를 지운다.
        # (InteractionResponse에는 delete_message가 없어 AttributeError로 응답이 누락됐었다.)
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass  # 이미 delete_after로 지워졌어도 세션은 계속 진행한다.

        user_scores = await async_load_scores(self.user_id)
        tickets = _coerce_int(user_scores.get("slot_ticket"), 0)
        if tickets <= 0:
            await interaction.followup.send("사용할 미니슬롯 티켓이 없습니다.", ephemeral=True)
            return
        session = MiniSlotSession(self.user_id, tickets)
        await session.start(interaction.channel)


async def send_daily_notice(ctx, result) -> None:
    """일일 부스터 지급 결과 안내(+[얻기] 버튼). 지급이 없었으면 아무것도 보내지 않는다."""
    notice = format_booster_gain(result)
    if not notice:
        return
    try:
        await ctx.send(
            notice,
            view=DailyClaimView(str(ctx.author.id)),
            delete_after=NOTICE_SECONDS,
        )
    except discord.HTTPException:
        logger.exception("일일 부스터 안내 전송 실패 (user_id=%s)", ctx.author.id)
