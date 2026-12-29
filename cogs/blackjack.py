import asyncio
import json
import os
import random

import discord
from discord.ext import commands

from daily_claim import send_daily_notice
from utils import (
    apply_game_reward,
    async_check_level,
    async_grant_daily_booster,
    format_chip_balance,
    refresh_scores,
    update_user,
)

active_blackjack_games: dict[str, bool] = {}
blackjack_data: dict[str, list] = {"deck": []}
DECK_FILE = "blackjack_deck.json"
BLACKJACK_TIMEOUT_SECONDS = 180
_deck_lock = asyncio.Lock()


def _load_deck_sync() -> dict:
    if os.path.exists(DECK_FILE):
        with open(DECK_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"deck": []}


def _save_deck_sync(data: dict) -> None:
    with open(DECK_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


async def async_load_deck():
    global blackjack_data
    async with _deck_lock:
        blackjack_data = await asyncio.to_thread(_load_deck_sync)


async def async_save_deck():
    async with _deck_lock:
        snapshot = {"deck": list(blackjack_data.get("deck", []))}
        await asyncio.to_thread(_save_deck_sync, snapshot)


def create_deck():
    suits = ['♠', '♥', '♦', '♣']
    values = list(range(1, 14))
    deck = [[value, suit] for value in values for suit in suits] * 8
    return deck


def card_value_to_string(value):
    return {1: 'A', 11: 'J', 12: 'Q', 13: 'K'}.get(value, str(value))


def format_card(card):
    value, suit = card
    return f"{card_value_to_string(value)}{suit}"


def calculate_hand_value(hand):
    value = 0
    aces = 0
    for card in hand:
        if card[0] == 1:
            aces += 1
            value += 11
        else:
            value += min(card[0], 10)
    while value > 21 and aces:
        value -= 10
        aces -= 1
    return value


class BlackjackGame:
    def __init__(self, user_id, bet, deck):
        self.user_id = user_id
        self.bet = bet
        self.deck = deck
        self.player_cards = [self.deck.pop(), self.deck.pop()]
        self.dealer_cards = [self.deck.pop(), self.deck.pop()]
        self.player_stood = False

    def player_total(self):
        return calculate_hand_value(self.player_cards)

    def dealer_total(self):
        return calculate_hand_value(self.dealer_cards)

    def player_double_down(self):
        if self.player_stood:
            return None
        self.bet *= 2
        card = self.deck.pop()
        self.player_cards.append(card)
        if self.player_total() > 21:
            self.bet *= -1
        self.player_stood = True
        return card

    def player_hit(self):
        if self.player_stood:
            return None
        card = self.deck.pop()
        self.player_cards.append(card)
        total = self.player_total()
        if total >= 21:
            if total > 21:
                self.bet *= -1
            self.player_stood = True
        return card

    def player_stand(self):
        self.player_stood = True

    def dealer_hit(self):
        card = self.deck.pop()
        self.dealer_cards.append(card)
        return card, self.dealer_total()


class BlackjackView(discord.ui.View):
    def __init__(self, game: BlackjackGame):
        super().__init__(timeout=BLACKJACK_TIMEOUT_SECONDS)
        self.game = game
        self.timed_out = False

    async def on_timeout(self):
        self.timed_out = True
        self.clear_items()
        self.stop()

    def make_embed(self, user_scores: dict):
        player_str = " ".join(format_card(card) for card in self.game.player_cards)
        dealer_first = format_card(self.game.dealer_cards[0])
        deck_count = len(self.game.deck)
        embed = discord.Embed(title="블랙잭", description=f"베팅: {self.game.bet}칩 | 덱 남음: {deck_count}")
        embed.add_field(name="플레이어", value=f"{player_str}\n합: {self.game.player_total()}", inline=False)
        embed.add_field(name="딜러(공개)", value=f"[{dealer_first}, ??]", inline=False)
        return embed

    @discord.ui.button(custom_id="action_double_down", label="더블 다운", style=discord.ButtonStyle.primary)
    async def double_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) == self.game.user_id:
            await async_grant_daily_booster(self.game.user_id)
            card = self.game.player_double_down()
            if card is None:
                await interaction.response.send_message("이미 스탠드 상태입니다.", ephemeral=True)
                return
            await interaction.response.defer()
            user_scores = await async_check_level(self.game.user_id)
            embed = self.make_embed(user_scores)
            self.clear_items()
            if interaction.message is not None:
                await interaction.message.edit(embed=embed, view=self)
            self.stop()

    @discord.ui.button(custom_id="action_hit", label="히트", style=discord.ButtonStyle.primary)
    async def hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) == self.game.user_id:
            await async_grant_daily_booster(self.game.user_id)
            card = self.game.player_hit()
            if card is None:
                await interaction.response.send_message("이미 스탠드 상태입니다.", ephemeral=True)
                return
            await interaction.response.defer()
            for child in self.children:
                if isinstance(child, discord.ui.Button) and child.custom_id == "action_double_down":
                    child.disabled = True
            user_scores = await async_check_level(self.game.user_id)
            embed = self.make_embed(user_scores)

            if self.game.player_total() >= 21:
                self.clear_items()
            if interaction.message is not None:
                await interaction.message.edit(embed=embed, view=self)

            if self.game.player_total() >= 21:
                self.stop()

    @discord.ui.button(custom_id="action_stand", label="스탠드", style=discord.ButtonStyle.secondary)
    async def stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if str(interaction.user.id) == self.game.user_id:
            await async_grant_daily_booster(self.game.user_id)
            self.game.player_stand()
            await interaction.response.defer()
            user_scores = await async_check_level(self.game.user_id)
            embed = self.make_embed(user_scores)
            self.clear_items()
            if interaction.message is not None:
                await interaction.message.edit(embed=embed, view=self)
            self.stop()


class BlackjackCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name='블랙잭판엎기')
    async def blackjack_shuffle(self, ctx):
        booster_result = await async_grant_daily_booster(str(ctx.author.id))
        await async_load_deck()
        blackjack_data["deck"] = create_deck()
        await ctx.send("손님...! 이러시면 안됩니다...!\n카드가 다 쏟아졌으니, 덱을 새로 준비해드리는게 낫겠습니다...")
        random.shuffle(blackjack_data["deck"])
        await async_save_deck()
        await send_daily_notice(ctx, booster_result)

    @commands.command(name='블랙잭')
    async def blackjack(self, ctx, bet: int = 500):
        await async_load_deck()
        user_id = str(ctx.author.id)
        booster_result = await async_grant_daily_booster(user_id)
        if user_id in active_blackjack_games:
            await ctx.send("이미 진행 중인 블랙잭 게임이 있습니다.")
            await send_daily_notice(ctx, booster_result)
            return

        active_blackjack_games[user_id] = True

        try:
            user_scores = await async_check_level(user_id)

            if len(blackjack_data.get("deck", [])) <= 104:
                blackjack_data["deck"] = create_deck()
                await ctx.send("새로운 덱으로 준비해 드리지요...")
                random.shuffle(blackjack_data["deck"])
                await async_save_deck()

            deck = blackjack_data["deck"]

            if user_scores.get("chips", 0) < bet:
                await ctx.send(
                    f"죄송합니다, {ctx.author.display_name}님. 가지고 계신 칩의 개수가 부족합니다.\n"
                    "매일 첫 활동으로 지급되는 부스터를 활용해 보세요."
                )
                return
            elif bet > 500:
                await ctx.send("최대 배팅은 칩 500개입니다.")
                return
            elif bet < 1:
                await ctx.send("칩을... 걸어주십시오.")
                return

            game = BlackjackGame(user_id, bet, deck)
            view = BlackjackView(game)
            user_scores = await async_check_level(user_id)
            embed = view.make_embed(user_scores)
            msg = await ctx.send(embed=embed, view=view)

            await asyncio.sleep(0.5)
            await view.wait()
            if view.timed_out and not game.player_stood:
                timeout_embed = discord.Embed(
                    title="블랙잭 시간 초과",
                    description="시간이 초과되어 게임을 종료합니다. (베팅 칩은 차감되지 않았습니다.)",
                )
                await msg.edit(embed=timeout_embed, view=None)
                await async_save_deck()
                return

            if game.player_total() <= 21:
                await asyncio.sleep(0.4)
                while game.dealer_total() < 17:
                    game.dealer_hit()
                    user_scores = await async_check_level(user_id)
                    await msg.edit(embed=view.make_embed(user_scores), view=None)
                    await asyncio.sleep(0.6)

            msg2_value = ""

            is_player_natural = (game.player_total() == 21 and len(game.player_cards) == 2)
            is_dealer_natural = (game.dealer_total() == 21 and len(game.dealer_cards) == 2)

            if game.player_total() > 21:
                msg2_value = "버스트했습니다. 패배하셨습니다."
            elif is_player_natural and not is_dealer_natural:
                msg2_value = "블랙잭! 1.5배의 배당금을 받습니다."
                game.bet = int(game.bet * 1.5)
            elif game.dealer_total() > 21:
                msg2_value = "딜러가 버스트했습니다. 승리하셨습니다."
            elif game.dealer_total() == game.player_total():
                if is_dealer_natural and not is_player_natural:
                    msg2_value = "딜러의 블랙잭! 패배하셨습니다."
                    game.bet *= -1
                else:
                    msg2_value = "무승부입니다."
                    game.bet = 0
            elif game.dealer_total() > game.player_total():
                msg2_value = "딜러가 합이 더 크므로, 패배하셨습니다."
                game.bet *= -1
            else:
                msg2_value = "손님의 합이 더 크므로, 승리하셨습니다."

            final_bet = game.bet

            def settle_blackjack(user_scores):
                refresh_scores(user_scores)
                if final_bet >= 0:
                    return apply_game_reward(user_scores, int(abs(final_bet)), exp_rate=0.05)
                # 패배: 건 칩만큼 차감한다. (더블 다운이면 두 배; 마이너스 칩 허용은 의도 사양)
                user_scores["chips"] -= abs(final_bet)
                return 0

            user_scores, bonus = await update_user(user_id, settle_blackjack)
            if final_bet >= 0:
                msg2_value += f"\n{format_chip_balance(user_scores, final_bet, bonus)}"
            else:
                msg2_value += f"\n칩 {final_bet} {format_chip_balance(user_scores)}"

            final_embed = discord.Embed(title="블랙잭 결과", description=msg2_value)
            final_embed.add_field(
                name="플레이어 최종",
                value=f"{' '.join(format_card(card) for card in game.player_cards)} (합: {game.player_total()})",
                inline=False,
            )
            final_embed.add_field(
                name="딜러 최종",
                value=f"{' '.join(format_card(card) for card in game.dealer_cards)} (합: {game.dealer_total()})",
                inline=False,
            )
            await msg.edit(embed=final_embed, view=None)

            await async_save_deck()

        finally:
            active_blackjack_games.pop(user_id, None)
            await send_daily_notice(ctx, booster_result)


async def setup(bot):
    await bot.add_cog(BlackjackCog(bot))
