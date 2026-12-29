import asyncio
import discord
from discord.ext import commands

from daily_claim import send_daily_notice
from mahjong_engine import (
    MahjongGame,
    TILE_LABEL,
    VALID_TILES,
    async_judge_all,
    is_tenpai,
    mahjong_calc_reward,
    mahjong_fail_msg,
    mahjong_result_msg,
    remaining_draws,
    tile_emoji,
    tiles_to_str,
)
from utils import (
    apply_game_reward,
    async_check_level,
    async_grant_daily_booster,
    format_chip_balance,
    refresh_scores,
    update_user,
)

active_mahjong_games: dict[str, MahjongGame] = {}


def _mahjong_hand_str(game: MahjongGame) -> str:
    hand = tiles_to_str(sorted(game.hand, key=lambda t: VALID_TILES.index(t)))
    draw = tile_emoji(game.draw) if game.draw else ""
    kan = "  ".join(tiles_to_str(k) for k in game.kans) if game.kans else ""
    parts = [p for p in [hand, draw, kan] if p]
    return "  ".join(parts)


def _mahjong_info_str(game: MahjongGame, title: str = "🀄 마작 도전") -> str:
    return (
        f"**{title}**\n"
        f"도라: {game.dora_str()}  패산: {remaining_draws(game.wall)}장  {game.status_str()}"
    )


async def _handle_mahjong_timeout(game: MahjongGame, message: discord.Message) -> None:
    """모든 마작 View의 공통 타임아웃 정리 (세션 영구 잠금 방지)."""
    active_mahjong_games.pop(game.user_id, None)
    try:
        if game.hand_msg:
            await game.hand_msg.edit(content="⏰ 시간 초과")
        await message.edit(content="⏰ 시간 초과로 마작이 종료되었습니다.", view=None)
    except Exception:
        pass


class MahjongDiscardView(discord.ui.View):
    def __init__(self, game: MahjongGame, message: discord.Message):
        super().__init__(timeout=180)
        self.game = game
        self.message = message

        sorted_hand = sorted(game.hand, key=lambda t: VALID_TILES.index(t))
        last_row = (len(sorted_hand) - 1) // 4

        for i, tile in enumerate(sorted_hand):
            btn: discord.ui.Button = discord.ui.Button(
                label=TILE_LABEL.get(tile, tile),
                custom_id=f"mj_discard_{i}_{tile}",
                style=discord.ButtonStyle.secondary,
                disabled=game.riichi,
                row=i // 4,
            )
            btn.callback = self._make_discard_cb(tile)  # type: ignore[method-assign]
            self.add_item(btn)

        if game.draw:
            tsumo_available = game.riichi and game.can_tsumo()
            draw_btn: discord.ui.Button = discord.ui.Button(
                label=f"★{TILE_LABEL.get(game.draw, game.draw)}",
                custom_id=f"mj_discard_draw_{game.draw}",
                style=discord.ButtonStyle.primary,
                disabled=tsumo_available,
                row=last_row,
            )
            draw_btn.callback = self._make_discard_cb(game.draw)  # type: ignore[method-assign]
            self.add_item(draw_btn)

        tsumo_ok = game.can_tsumo()
        riichi_ok = game.can_riichi()
        ankan_ok = bool(game.can_ankan())
        action_row = min(last_row + 1, 4)

        for label, cid, ok, style_on in [
            ("쯔모", "mj_tsumo", tsumo_ok, discord.ButtonStyle.success),
            ("리치", "mj_riichi", riichi_ok, discord.ButtonStyle.danger),
            ("안깡", "mj_ankan", ankan_ok, discord.ButtonStyle.primary),
        ]:
            action_btn: discord.ui.Button = discord.ui.Button(
                label=label,
                custom_id=cid,
                style=style_on if ok else discord.ButtonStyle.secondary,
                disabled=not ok,
                row=action_row,
            )
            if cid == "mj_tsumo":
                action_btn.callback = self._tsumo_cb  # type: ignore[method-assign]
            elif cid == "mj_riichi":
                action_btn.callback = self._riichi_cb  # type: ignore[method-assign]
            else:
                action_btn.callback = self._ankan_cb  # type: ignore[method-assign]
            self.add_item(action_btn)

    async def _check_user(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.game.user_id:
            await interaction.response.send_message("이 게임은 호출자만 조작할 수 있습니다.", ephemeral=True)
            return False
        await async_grant_daily_booster(self.game.user_id)
        return True

    def _make_discard_cb(self, tile: str):
        async def callback(interaction: discord.Interaction):
            if not await self._check_user(interaction):
                return
            if not self.game.do_discard(tile):
                await interaction.response.send_message("버릴 수 없는 패입니다.", ephemeral=True)
                return
            self.stop()
            await interaction.response.defer()
            await _mahjong_next_turn(interaction, self.game, self.message)
        return callback

    async def _tsumo_cb(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        self.game.do_tsumo_win()
        self.stop()
        await interaction.response.defer()
        await _mahjong_end(interaction, self.game, self.message)

    async def _riichi_cb(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        self.stop()
        await interaction.response.defer()
        view = MahjongRiichiSelectView(self.game, self.message)
        await self.message.edit(
            content=_mahjong_info_str(self.game, "🀄 리치 — 버릴 패 선택"),
            view=view,
        )

    async def _ankan_cb(self, interaction: discord.Interaction):
        if not await self._check_user(interaction):
            return
        candidates = self.game.can_ankan()
        self.stop()
        await interaction.response.defer()
        if len(candidates) == 1:
            self.game.do_ankan(candidates[0])
            tile = self.game.do_rinshan_draw()
            if tile is None:
                await _mahjong_end_empty(interaction, self.game, self.message)
                return
            if self.game.hand_msg:
                await self.game.hand_msg.edit(content=_mahjong_hand_str(self.game))
            view = MahjongDiscardView(self.game, self.message)
            await self.message.edit(
                content=_mahjong_info_str(self.game, "🀄 안깡 — 영상패 드로우"),
                view=view,
            )
        else:
            ankan_view = MahjongAnkanSelectView(self.game, self.message, candidates)
            await self.message.edit(
                content=_mahjong_info_str(self.game, "🀄 안깡할 패 선택"),
                view=ankan_view,
            )

    async def on_timeout(self):
        await _handle_mahjong_timeout(self.game, self.message)


class MahjongRiichiSelectView(discord.ui.View):
    def __init__(self, game: MahjongGame, message: discord.Message):
        super().__init__(timeout=60)
        self.game = game
        self.message = message
        full = game.hand + ([game.draw] if game.draw else [])

        for i, tile in enumerate(sorted(full, key=lambda t: VALID_TILES.index(t))):
            test = full.copy()
            test.remove(tile)
            can = is_tenpai(test)
            btn: discord.ui.Button = discord.ui.Button(
                label=TILE_LABEL.get(tile, tile),
                custom_id=f"mj_riichi_sel_{i}_{tile}",
                style=discord.ButtonStyle.primary if can else discord.ButtonStyle.secondary,
                disabled=not can,
                row=i // 4,
            )
            btn.callback = self._make_cb(tile)  # type: ignore[method-assign]
            self.add_item(btn)

    def _make_cb(self, tile: str):
        async def callback(interaction: discord.Interaction):
            if str(interaction.user.id) != self.game.user_id:
                await interaction.response.send_message("호출자만 조작할 수 있습니다.", ephemeral=True)
                return
            await async_grant_daily_booster(self.game.user_id)
            self.game.do_riichi(tile)
            self.stop()
            await interaction.response.defer()
            await _mahjong_next_turn(interaction, self.game, self.message)
        return callback

    async def on_timeout(self):
        await _handle_mahjong_timeout(self.game, self.message)


class MahjongAnkanSelectView(discord.ui.View):
    def __init__(self, game: MahjongGame, message: discord.Message, candidates: list):
        super().__init__(timeout=60)
        self.game = game
        self.message = message
        for tile in candidates:
            btn: discord.ui.Button = discord.ui.Button(
                label=TILE_LABEL.get(tile, tile),
                custom_id=f"mj_ankan_sel_{tile}",
                style=discord.ButtonStyle.primary,
            )
            btn.callback = self._make_cb(tile)  # type: ignore[method-assign]
            self.add_item(btn)

    def _make_cb(self, tile: str):
        async def callback(interaction: discord.Interaction):
            if str(interaction.user.id) != self.game.user_id:
                await interaction.response.send_message("호출자만 조작할 수 있습니다.", ephemeral=True)
                return
            await async_grant_daily_booster(self.game.user_id)
            self.game.do_ankan(tile)
            rinshan = self.game.do_rinshan_draw()
            self.stop()
            await interaction.response.defer()
            if rinshan is None:
                await _mahjong_end_empty(interaction, self.game, self.message)
                return
            if self.game.hand_msg:
                await self.game.hand_msg.edit(content=_mahjong_hand_str(self.game))
            view = MahjongDiscardView(self.game, self.message)
            await self.message.edit(
                content=_mahjong_info_str(self.game, "🀄 안깡 — 영상패 드로우"),
                view=view,
            )
        return callback

    async def on_timeout(self):
        await _handle_mahjong_timeout(self.game, self.message)


class MahjongRiichiWaitView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(
            label="자동 진행 중...",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            row=0,
        ))


async def _mahjong_next_turn(interaction, game: MahjongGame, message: discord.Message):
    """다음 턴을 진행한다. 리치 중 자동 쯔모기리는 재귀 대신 while 루프로 처리한다."""
    while True:
        tile = game.do_draw()
        if tile is None:
            await _mahjong_end_empty(interaction, game, message)
            return

        if game.hand_msg:
            await game.hand_msg.edit(content=_mahjong_hand_str(game))

        if game.riichi:
            if game.can_tsumo():
                view = MahjongDiscardView(game, message)
                await message.edit(content=_mahjong_info_str(game), view=view)
                return
            await message.edit(content=_mahjong_info_str(game), view=MahjongRiichiWaitView())
            await asyncio.sleep(1)
            assert game.draw is not None
            game.do_discard(game.draw)
            continue

        view = MahjongDiscardView(game, message)
        await message.edit(content=_mahjong_info_str(game), view=view)
        return


async def _mahjong_end(interaction, game: MahjongGame, message: discord.Message):
    user_id = game.user_id
    data = game.score_tiles()
    result = await async_judge_all(
        hand14=data["hand"],
        kans=data["kans"],
        tsumo_tile=data["tsumo_tile"],
        riichi=data["riichi"],
        double_riichi=data["double_riichi"],
        ippatsu=data["ippatsu"],
        rinshan_win=data["rinshan_win"],
        is_first_draw=len(game.discards) == 0 and len(game.kans) == 0,
        is_last_draw=data["is_last_draw"],
        doras=data["doras"],
        ura_doras=data["ura_doras"],
    )
    active_mahjong_games.pop(user_id, None)

    if game.hand_msg:
        full_hand = game.hand + ([game.tsumo_tile] if game.tsumo_tile else [])
        await game.hand_msg.edit(
            content=tiles_to_str(sorted(full_hand, key=lambda t: VALID_TILES.index(t)))
        )

    reward = 0
    if result["reward_eligible"]:
        reward = mahjong_calc_reward(result["total_multiplier"], remaining_draws(game.wall))

    def settle_mahjong(user_scores):
        refresh_scores(user_scores)
        if result["reward_eligible"]:
            return apply_game_reward(user_scores, reward, exp_rate=0.25)
        return 0

    user_scores, bonus = await update_user(user_id, settle_mahjong)

    result_msg = mahjong_result_msg(game, result)
    result_msg += f"\n{format_chip_balance(user_scores, reward, bonus)}"
    await message.edit(content=result_msg, view=None)


async def _mahjong_end_empty(interaction, game: MahjongGame, message: discord.Message):
    user_id = game.user_id
    user_scores = await async_check_level(user_id)
    active_mahjong_games.pop(user_id, None)

    if game.hand_msg:
        await game.hand_msg.edit(content=_mahjong_hand_str(game))
    await message.edit(
        content=f"{mahjong_fail_msg(game)}\n{format_chip_balance(user_scores)}",
        view=None,
    )


class MahjongCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="마작")
    async def mahjong_start(self, ctx):
        user_id = str(ctx.author.id)
        booster_result = await async_grant_daily_booster(user_id)
        await async_check_level(user_id)

        if user_id in active_mahjong_games:
            await ctx.send(f"{ctx.author.mention} 이미 진행 중인 게임이 있습니다.")
            await send_daily_notice(ctx, booster_result)
            return

        game = MahjongGame(user_id)
        active_mahjong_games[user_id] = game

        tile = game.do_draw()
        if tile is None:
            await ctx.send("패산 오류가 발생했습니다.")
            active_mahjong_games.pop(user_id, None)
            await send_daily_notice(ctx, booster_result)
            return

        hand_msg = await ctx.send(content=_mahjong_hand_str(game))
        game.hand_msg = hand_msg
        msg = await ctx.send(content=_mahjong_info_str(game, "🀄 마작 도전 시작!"))
        view = MahjongDiscardView(game, msg)
        await msg.edit(view=view)
        await send_daily_notice(ctx, booster_result)


async def setup(bot):
    await bot.add_cog(MahjongCog(bot))
