"""주방 & 요리상점 디스코드 Cog.

명령어:
- `손목걸고 주방`: 시그니처 의뢰(숫자야구), 보유 재료/요리 확인 + 접두사 없는 요리 세션 진입
- `손목걸고 요리상점`: 도구 해금, Lv.100/Lv.10 주방 업그레이드, 경매장 저렴한순 매칭 구매 + NPC 120%(2시간 대기 / 7,200칩 긴급도매)
(모든 공개 메시지는 10분 뒤 자동 회수)
"""

import asyncio
from collections import Counter
import json
import time
from typing import Any

import discord
from discord.ext import commands

from cooking_engine import evaluate_cooking, parse_cooking_input
import farm_db
from farm_data import (
    AUTO_DELETE_SECONDS,
    COOKING_TOOLS,
    CROP_ORDER,
    CROPS,
    KITCHEN_UPGRADES,
    NPC_BUY_MARKUP,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    format_duration,
)
from farm_engine import calc_chip_speedup_cost
from session_manager import text_sessions
import utils

COOKING_SESSION_GROUP = "cooking"
COOKING_SESSION_TIMEOUT = 180.0


def _deduct_chips_strict(user_scores: dict[str, Any], cost: int) -> bool:
    current = int(user_scores.get("chips", 0))
    if cost <= 0 or current < cost:
        return False
    user_scores["chips"] = current - cost
    return True


def _build_kitchen_embed(
    user_name: str,
    profile: dict[str, Any],
    crop_totals: dict[str, int],
    dishes_inv: list[dict[str, Any]],
    commission: dict[str, Any] | None,
    note: str = "",
) -> discord.Embed:
    embed = discord.Embed(title=f"🍳 {user_name}님의 주방", color=discord.Color.orange())
    tools_str = " ".join(
        f"{COOKING_TOOLS[t].emoji}{COOKING_TOOLS[t].name}"
        for t in profile["tools"]
        if t in COOKING_TOOLS
    )
    codex_cnt = len(profile["codex"])
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 📖 **시그니처 도감:** `{codex_cnt}/{len(SIGNATURE_RECIPES)}`\n"
        f"🔧 **보유 도구:** {tools_str}"
    )

    if commission is not None and commission["recipe_id"] in SIGNATURE_RECIPES:
        rec = SIGNATURE_RECIPES[str(commission["recipe_id"])]
        history = json.loads(commission["history_json"] or "[]")
        hist_text = "\n".join(history[-4:]) if history else "아직 추리 기록이 없습니다."
        embed.add_field(
            name=f"📜 현재 시그니처 의뢰: [{rec.name}] (재료 {len(rec.steps)}종)",
            value=f"💡 *{rec.hint}*\n{hist_text}",
            inline=False,
        )
    else:
        embed.add_field(
            name="📜 시그니처 의뢰",
            value="진행 중인 의뢰가 없습니다. 아래 **[새 의뢰 받기]**를 눌러보세요!",
            inline=False,
        )

    crops_txt = (
        " · ".join(
            f"{CROPS[cid].emoji}{CROPS[cid].name}×{crop_totals[cid]}"
            for cid in CROP_ORDER
            if crop_totals.get(cid, 0) > 0
        )
        or "보유 재료 없음 (농사 또는 요리상점 구매 이용)"
    )
    embed.add_field(name="🧺 보유 재료", value=crops_txt[:1000], inline=False)

    dishes_txt = (
        " · ".join(
            f"{i['display_name'] or i['item_id']}×{i['qty']}({i['unit_value']}G)"
            for i in dishes_inv
        )
        or "완성된 요리 없음"
    )
    embed.add_field(name="🍽️ 완성 요리", value=dishes_txt[:1000], inline=False)

    if note:
        embed.add_field(name="📢 안내", value=note, inline=False)

    embed.set_footer(text="요리 모드: 접두사 없이 입력 (예: 감자 솥 당근 솥 밀가루 팬)")
    return embed


class KitchenMainView(discord.ui.View):
    def __init__(self, cog: "KitchenCog", user_id: int, channel_id: int) -> None:
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.channel_id = channel_id

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    @discord.ui.button(label="🔥 요리 시작 (접두사 생략)", style=discord.ButtonStyle.success, row=0)
    async def start_cook_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 주방만 이용할 수 있습니다.", ephemeral=True)
            return
        if text_sessions.has_active(str(self.user_id)):
            await interaction.response.send_message(
                "이미 다른 텍스트 입력 세션이 진행 중입니다. `손목걸고 탈출`로 종료해 주세요.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "🔥 **요리 모드 시작!** 이제 `손목걸고` 없이 바로 단어만 입력하세요.\n"
            "• 예시 1: `감자 솥 당근 솥 밀가루 팬` (재료별 도구 지정)\n"
            "• 예시 2: `감자 당근 양배추 솥` (한 도구로 일괄 조리)\n"
            "• 종료: `탈출` 또는 `종료`",
            delete_after=AUTO_DELETE_SECONDS,
        )
        if isinstance(interaction.channel, discord.abc.Messageable):
            self.cog.bot.loop.create_task(
                self.cog.run_cooking_session(interaction.channel, interaction.user)
            )

    @discord.ui.button(label="📜 새 의뢰 받기", style=discord.ButtonStyle.primary, row=0)
    async def new_comm_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
            return

        def _assign() -> tuple[dict[str, Any], dict[str, int], list[dict[str, Any]], dict[str, Any]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, _, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                farm_db.assign_new_commission(conn, str(self.user_id), profile["tools"])
                comm = dict(
                    conn.execute(
                        "SELECT * FROM kitchen_commissions WHERE user_id = ?",
                        (str(self.user_id),),
                    ).fetchone()
                )
                crop_totals = farm_db.get_crop_totals(conn, str(self.user_id), include_ruined=False)
                dishes_inv = farm_db.get_inventory(conn, str(self.user_id), "dish")
                conn.commit()
                return profile, crop_totals, dishes_inv, comm

        profile, crop_totals, dishes_inv, comm = await asyncio.to_thread(_assign)
        embed = _build_kitchen_embed(
            interaction.user.display_name,
            profile,
            crop_totals,
            dishes_inv,
            comm,
            "📜 새로운 시그니처 의뢰를 받았습니다!",
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="💰 요리 전량 도매", style=discord.ButtonStyle.secondary, row=0)
    async def sell_dishes_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
            return

        def _sell() -> tuple[str, dict[str, Any], dict[str, int], list[dict[str, Any]], dict[str, Any] | None]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                dishes = farm_db.get_inventory(conn, str(self.user_id), "dish")
                total_gold = 0
                total_qty = 0
                for d in dishes:
                    qty = int(d["qty"])
                    total_gold += int(d["unit_value"]) * qty
                    total_qty += qty
                    conn.execute(
                        "DELETE FROM farm_inventory WHERE user_id = ? AND item_type = 'dish' AND item_id = ?",
                        (str(self.user_id), str(d["item_id"])),
                    )
                if total_qty > 0:
                    conn.execute(
                        "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                        (total_gold, str(self.user_id)),
                    )
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                crop_totals = farm_db.get_crop_totals(conn, str(self.user_id), include_ruined=False)
                comm_row = conn.execute(
                    "SELECT * FROM kitchen_commissions WHERE user_id = ?",
                    (str(self.user_id),),
                ).fetchone()
                conn.commit()
                msg = (
                    f"💰 완성 요리 {total_qty}접시 도매 납품 완료! **+{total_gold:,}G**"
                    if total_qty > 0
                    else "판매할 완성 요리가 없습니다."
                )
                return msg, profile, crop_totals, [], (dict(comm_row) if comm_row else None)

        msg, profile, crop_totals, dishes_inv, comm = await asyncio.to_thread(_sell)
        embed = _build_kitchen_embed(interaction.user.display_name, profile, crop_totals, dishes_inv, comm, msg)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="📖 도감", style=discord.ButtonStyle.secondary, row=0)
    async def codex_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 확인할 수 있습니다.", ephemeral=True)
            return

        def _load_codex() -> list[str]:
            with farm_db.get_farm_conn() as conn:
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                return list(profile["codex"])

        codex = await asyncio.to_thread(_load_codex)
        if not codex:
            await interaction.response.send_message(
                "아직 해금된 시그니처 레시피가 없습니다. 요리 모드에서 의뢰를 맞혀보세요!",
                ephemeral=True,
            )
            return
        lines: list[str] = []
        for rid in codex:
            rec = SIGNATURE_RECIPES.get(rid)
            if not rec:
                continue
            step_str = " → ".join(
                f"{CROPS[cid].name}({COOKING_TOOLS[tid].name})"
                for cid, tid in rec.steps
            )
            lines.append(f"⭐ **{rec.name}**: `{step_str}`")
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)


# ── 요리상점 (도구 해금, 주방 업글, 경매장 구매 & NPC 120% 조달) ───────
def _load_kshop_sync(user_id: int) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int], list[str]]:
    now = time.time()
    with farm_db.get_farm_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        profile, _, logs = farm_db.settle_user_farm(conn, str(user_id), now_ts=now)
        orders = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM market_orders WHERE buyer_id = ? AND status = 'open' ORDER BY order_id",
                (str(user_id),),
            ).fetchall()
        ]
        # 경매장 최저가 조회 (본인 매물 및 요리 불가 망한 작물 제외)
        min_prices: dict[str, int] = {}
        rows = conn.execute(
            """
            SELECT crop_id, MIN(unit_price) AS min_p
            FROM auction_listings
            WHERE status = 'open' AND expires_at > ?
              AND (npc_buy_at IS NULL OR npc_buy_at > ?)
              AND seller_id != ? AND freshness != 'ruined'
            GROUP BY crop_id
            """,
            (now, now, str(user_id)),
        ).fetchall()
        for r in rows:
            min_prices[str(r["crop_id"])] = int(r["min_p"])
        conn.commit()
        return profile, orders, min_prices, logs


def _build_kitchen_shop_embed(
    user_name: str,
    profile: dict[str, Any],
    open_orders: list[dict[str, Any]],
    min_prices: dict[str, int],
    note: str = "",
) -> discord.Embed:
    now = time.time()
    embed = discord.Embed(title=f"🏪 {user_name}님의 요리상점 & 재료 구매", color=discord.Color.gold())
    embed.description = (
        f"🪙 **보유 골드:** `{profile['gold']:,}G`\n"
        f"🏛️ 경매장에 유저 매물이 있으면 저렴한 순으로 바로 구매하며, "
        f"없으면 **NPC 120%(2시간 대기 / 7,200칩 긴급도매)**를 이용할 수 있습니다."
    )

    tool_lines = []
    for tid, tdef in COOKING_TOOLS.items():
        owned = tid in profile["tools"]
        status = "✅ 보유" if owned else f"🔒 `{tdef.unlock_cost:,}G`"
        tool_lines.append(f"• {tdef.emoji} **{tdef.name}** — {status}")
    embed.add_field(name="🔧 조리 도구", value="\n".join(tool_lines), inline=True)

    upg_lines = []
    for uid_key, udef in KITCHEN_UPGRADES.items():
        lv = int(profile["upgrades"].get(uid_key, 0))
        nxt = f"{udef.cost_for_next(lv):,}G" if lv < udef.max_level else "MAX"
        upg_lines.append(f"• **{udef.name}** `Lv.{lv}/{udef.max_level}` ({nxt})\n  └ {udef.summary}")
    embed.add_field(name="📈 주방 업그레이드", value="\n".join(upg_lines), inline=True)

    if min_prices:
        m_str = " · ".join(
            f"{CROPS[c].emoji}{CROPS[c].name} `{p}G~`"
            for c, p in min_prices.items()
            if c in CROPS
        )
        embed.add_field(name="🏛️ 경매장 최저가 매물", value=m_str[:1000], inline=False)

    if open_orders:
        order_lines = []
        for o in open_orders[:5]:
            cid = str(o["crop_id"])
            rem = max(0.0, float(o["npc_ready_at"]) - now)
            skip_chips = calc_chip_speedup_cost(rem)
            order_lines.append(
                f"• #{o['order_id']} {CROPS[cid].emoji}{CROPS[cid].name} ×{o['qty']} "
                f"(NPC 배송까지 {format_duration(rem)} · 즉시 `{skip_chips:,}칩`)"
            )
        embed.add_field(name="🚚 대기 중인 NPC 주문", value="\n".join(order_lines), inline=False)

    if note:
        embed.add_field(name="📢 안내", value=note, inline=False)
    embed.set_footer(text="긴급도매: 7,200칩 + 기본가 120%")
    return embed


class KitchenShopBuySelect(discord.ui.Select):
    def __init__(self, user_id: int, profile: dict[str, Any]) -> None:
        self.user_id = user_id
        options: list[discord.SelectOption] = []
        for tid, tdef in COOKING_TOOLS.items():
            if tid not in profile["tools"]:
                options.append(
                    discord.SelectOption(
                        label=f"도구 해금: {tdef.name}",
                        value=f"tool:{tid}",
                        emoji=tdef.emoji,
                        description=f"비용: {tdef.unlock_cost:,}G",
                    )
                )
        for uid_key, udef in KITCHEN_UPGRADES.items():
            lv = int(profile["upgrades"].get(uid_key, 0))
            if lv < udef.max_level:
                options.append(
                    discord.SelectOption(
                        label=f"{udef.name} Lv.{lv + 1}",
                        value=f"upg:{uid_key}",
                        description=f"{udef.cost_for_next(lv):,}G · {udef.summary[:65]}",
                    )
                )
        if not options:
            options.append(discord.SelectOption(label="모든 도구·업그레이드 완료!", value="none"))
        super().__init__(placeholder="도구 해금 / 주방 업그레이드 선택", options=options[:25], row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 구매할 수 있습니다.", ephemeral=True)
            return
        val = self.values[0]
        if val == "none":
            await interaction.response.send_message("이미 모두 구매했습니다.", ephemeral=True)
            return

        def _buy() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                gold = int(profile["gold"])
                kind, key = val.split(":", 1)
                if kind == "tool":
                    tdef = COOKING_TOOLS[key]
                    tools = list(profile["tools"])
                    if key in tools:
                        msg = "이미 보유한 도구입니다."
                    elif gold < tdef.unlock_cost:
                        msg = f"골드가 부족합니다. (필요: {tdef.unlock_cost:,}G)"
                    else:
                        tools.append(key)
                        conn.execute(
                            "UPDATE farm_profile SET gold = gold - ?, tools_json = ? WHERE user_id = ?",
                            (tdef.unlock_cost, json.dumps(tools), str(self.user_id)),
                        )
                        msg = f"🔧 {tdef.emoji} **{tdef.name}** 해금 완료! (-{tdef.unlock_cost:,}G)"
                else:
                    udef = KITCHEN_UPGRADES[key]
                    upgrades = dict(profile["upgrades"])
                    lv = int(upgrades.get(key, 0))
                    if lv >= udef.max_level:
                        msg = "이미 최대 레벨입니다."
                    else:
                        cost = udef.cost_for_next(lv)
                        if gold < cost:
                            msg = f"골드가 부족합니다. (필요: {cost:,}G)"
                        else:
                            upgrades[key] = lv + 1
                            conn.execute(
                                "UPDATE farm_profile SET gold = gold - ?, upgrades_json = ? WHERE user_id = ?",
                                (cost, json.dumps(upgrades), str(self.user_id)),
                            )
                            msg = f"✅ **{udef.name} Lv.{lv + 1}** 구매 완료! (-{cost:,}G)"
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_buy)
        profile, orders, min_p, _ = await asyncio.to_thread(_load_kshop_sync, self.user_id)
        embed = _build_kitchen_shop_embed(interaction.user.display_name, profile, orders, min_p, msg)
        await interaction.response.edit_message(
            embed=embed,
            view=KitchenShopView(self.user_id, profile, min_p),
        )


class BuyIngredientSelect(discord.ui.Select):
    def __init__(self, user_id: int, min_prices: dict[str, int], mode: str) -> None:
        self.user_id = user_id
        self.mode = mode  # "auto" (경매장 우선→2h NPC) | "urgent" (7,200칩+120% 즉시)
        label_prefix = "⚡긴급도매" if mode == "urgent" else "📦구매"
        options = []
        for cid in CROP_ORDER[:25]:
            crop = CROPS[cid]
            npc_unit = max(1, int(round(crop.base_price * NPC_BUY_MARKUP)))
            if mode == "urgent":
                desc = f"3개 {npc_unit * 3:,}G + 7,200칩 (즉시 입고)"
            elif cid in min_prices:
                desc = f"경매장 최저 {min_prices[cid]}G~ (없으면 NPC {npc_unit}G·2h)"
            else:
                desc = f"유저 매물 없음 → NPC 3개 {npc_unit * 3:,}G (2시간 대기)"
            options.append(
                discord.SelectOption(
                    label=f"{label_prefix}: {crop.name} ×3",
                    value=cid,
                    emoji=crop.emoji,
                    description=desc[:100],
                )
            )
        super().__init__(
            placeholder="재료 3개 구매 (경매장 저렴한순 → 없으면 NPC 120%)",
            options=options,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 구매할 수 있습니다.", ephemeral=True)
            return
        cid = self.values[0]

        if self.mode == "urgent":
            urgent_chips = calc_chip_speedup_cost(NPC_WAIT_SECONDS)  # 7,200칩
            _, ok = await utils.update_user(self.user_id, lambda st: _deduct_chips_strict(st, urgent_chips))
            if not ok:
                await interaction.response.send_message(
                    f"긴급도매에는 2시간 분량 칩(`{urgent_chips:,}칩`)이 필요합니다.",
                    ephemeral=True,
                )
                return

            def _urgent() -> tuple[bool, str]:
                with farm_db.get_farm_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    ok_g, msg = farm_db.create_market_order(conn, str(self.user_id), cid, 3, instant=True)
                    conn.commit()
                    return ok_g, msg

            ok_g, msg = await asyncio.to_thread(_urgent)
            if not ok_g:
                # 골드 부족으로 실패 시 차감한 칩 환불
                await utils.update_user(
                    self.user_id,
                    lambda st: st.__setitem__("chips", int(st.get("chips", 0)) + urgent_chips),
                )
            else:
                msg += f" (-{urgent_chips:,}칩)"
        else:
            def _buy_or_order() -> str:
                with farm_db.get_farm_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    bought, _, m1 = farm_db.buy_crop_from_auction(conn, str(self.user_id), cid, 3)
                    rem = 3 - bought
                    msgs = [m1] if bought > 0 else []
                    if rem > 0:
                        _, m2 = farm_db.create_market_order(conn, str(self.user_id), cid, rem, instant=False)
                        msgs.append(m2)
                    conn.commit()
                    return "\n".join(msgs)

            msg = await asyncio.to_thread(_buy_or_order)

        profile, orders, min_p, _ = await asyncio.to_thread(_load_kshop_sync, self.user_id)
        embed = _build_kitchen_shop_embed(interaction.user.display_name, profile, orders, min_p, msg)
        await interaction.response.edit_message(
            embed=embed,
            view=KitchenShopView(self.user_id, profile, min_p, self.mode),
        )


class KitchenShopView(discord.ui.View):
    def __init__(
        self,
        user_id: int,
        profile: dict[str, Any],
        min_prices: dict[str, int],
        buy_mode: str = "auto",
    ) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.min_prices = min_prices
        self.buy_mode = buy_mode
        self.add_item(KitchenShopBuySelect(user_id, profile))
        self.add_item(BuyIngredientSelect(user_id, min_prices, buy_mode))

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    @discord.ui.button(label="🔄 일반구매 / ⚡긴급도매 전환", style=discord.ButtonStyle.primary, row=2)
    async def toggle_mode_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 조작할 수 있습니다.", ephemeral=True)
            return
        nxt_mode = "urgent" if self.buy_mode == "auto" else "auto"
        profile, orders, min_p, _ = await asyncio.to_thread(_load_kshop_sync, self.user_id)
        note = (
            "⚡ **긴급도매 모드** (2시간 칩 7,200칩 + 기본가 120%)"
            if nxt_mode == "urgent"
            else "📦 **일반 구매 모드** (경매장 우선 → 없으면 NPC 2시간)"
        )
        embed = _build_kitchen_shop_embed(interaction.user.display_name, profile, orders, min_p, note)
        await interaction.response.edit_message(
            embed=embed,
            view=KitchenShopView(self.user_id, profile, min_p, nxt_mode),
        )

    @discord.ui.button(label="⚡ NPC 대기 20분 단축 (1,200칩)", style=discord.ButtonStyle.danger, row=2)
    async def skip_20m_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        now = time.time()

        def _get_oldest() -> dict[str, Any] | None:
            with farm_db.get_farm_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM market_orders WHERE buyer_id = ? AND status = 'open' ORDER BY order_id LIMIT 1",
                    (str(self.user_id),),
                ).fetchone()
                return dict(row) if row else None

        order = await asyncio.to_thread(_get_oldest)
        if order is None:
            await interaction.response.send_message("단축할 대기 중인 NPC 주문이 없습니다.", ephemeral=True)
            return

        rem = max(0.0, float(order["npc_ready_at"]) - now)
        reduce_sec = min(1200.0, rem)
        cost = calc_chip_speedup_cost(reduce_sec)
        _, ok = await utils.update_user(self.user_id, lambda st: _deduct_chips_strict(st, cost))
        if not ok:
            await interaction.response.send_message(f"칩이 부족합니다! (`{cost:,}칩` 필요)", ephemeral=True)
            return

        def _apply_skip() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE market_orders SET npc_ready_at = npc_ready_at - ? WHERE order_id = ?",
                    (reduce_sec, int(order["order_id"])),
                )
                _, _, logs = farm_db.settle_user_farm(conn, str(self.user_id))
                conn.commit()
                msg = f"⚡ #{order['order_id']} 대기 {format_duration(reduce_sec)} 단축! (-{cost:,}칩)"
                if logs:
                    msg += "\n" + "\n".join(logs)
                return msg

        msg = await asyncio.to_thread(_apply_skip)
        profile, orders, min_p, _ = await asyncio.to_thread(_load_kshop_sync, self.user_id)
        embed = _build_kitchen_shop_embed(interaction.user.display_name, profile, orders, min_p, msg)
        await interaction.response.edit_message(
            embed=embed,
            view=KitchenShopView(self.user_id, profile, min_p, self.buy_mode),
        )


class KitchenCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        farm_db.init_farm_db()

    @commands.command(name="주방")
    async def kitchen_cmd(self, ctx: commands.Context) -> None:
        def _load() -> tuple[
            dict[str, Any], dict[str, int], list[dict[str, Any]], dict[str, Any] | None, list[str]
        ]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, _, logs = farm_db.settle_user_farm(conn, str(ctx.author.id))
                crop_totals = farm_db.get_crop_totals(conn, str(ctx.author.id), include_ruined=False)
                dishes_inv = farm_db.get_inventory(conn, str(ctx.author.id), "dish")
                comm_row = conn.execute(
                    "SELECT * FROM kitchen_commissions WHERE user_id = ?",
                    (str(ctx.author.id),),
                ).fetchone()
                conn.commit()
                return profile, crop_totals, dishes_inv, (dict(comm_row) if comm_row else None), logs

        profile, crop_totals, dishes_inv, comm, logs = await asyncio.to_thread(_load)
        embed = _build_kitchen_embed(ctx.author.display_name, profile, crop_totals, dishes_inv, comm, "\n".join(logs))
        await ctx.send(
            embed=embed,
            view=KitchenMainView(self, ctx.author.id, ctx.channel.id),
            delete_after=AUTO_DELETE_SECONDS,
        )

    @commands.command(name="요리상점")
    async def kitchen_shop_cmd(self, ctx: commands.Context) -> None:
        profile, orders, min_p, logs = await asyncio.to_thread(_load_kshop_sync, ctx.author.id)
        embed = _build_kitchen_shop_embed(ctx.author.display_name, profile, orders, min_p, "\n".join(logs))
        await ctx.send(
            embed=embed,
            view=KitchenShopView(ctx.author.id, profile, min_p),
            delete_after=AUTO_DELETE_SECONDS,
        )

    async def run_cooking_session(
        self,
        channel: discord.abc.Messageable | None,
        user: discord.User | discord.Member,
    ) -> None:
        if channel is None:
            return
        uid = str(user.id)
        escape_event = text_sessions.start(uid, group=COOKING_SESSION_GROUP, escapable=True)
        if escape_event is None:
            return

        def _check(m: discord.Message) -> bool:
            return m.author.id == user.id and m.channel.id == getattr(channel, "id", None)

        try:
            while True:
                msg_task = asyncio.create_task(
                    self.bot.wait_for("message", check=_check, timeout=COOKING_SESSION_TIMEOUT)
                )
                esc_task = asyncio.create_task(escape_event.wait())
                done, pending = await asyncio.wait(
                    {msg_task, esc_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()

                if esc_task in done:
                    await channel.send(
                        f"👋 {user.display_name}님의 요리 모드를 종료했습니다.",
                        delete_after=AUTO_DELETE_SECONDS,
                    )
                    break

                try:
                    msg = msg_task.result()
                except asyncio.TimeoutError:
                    await channel.send(
                        f"⏰ 3분간 입력이 없어 {user.display_name}님의 요리 모드를 종료했습니다.",
                        delete_after=AUTO_DELETE_SECONDS,
                    )
                    break

                content = msg.content.strip()
                if content in {"탈출", "종료", "끝", "나가기"}:
                    await channel.send(
                        f"👋 {user.display_name}님의 요리 모드를 종료했습니다.",
                        delete_after=AUTO_DELETE_SECONDS,
                    )
                    break
                if content.startswith("손목걸고 "):
                    continue

                steps = parse_cooking_input(content)
                if steps is None:
                    await channel.send(
                        "❓ 재료와 조리도구를 인식하지 못했습니다. "
                        "(예: `감자 솥 당근 솥 밀가루 팬` 또는 `감자 당근 양배추 솥` · 종료: `탈출`)",
                        delete_after=AUTO_DELETE_SECONDS,
                    )
                    continue

                reply = await asyncio.to_thread(self._execute_cook_sync, uid, steps)
                await channel.send(reply, delete_after=AUTO_DELETE_SECONDS)
        finally:
            text_sessions.finish(uid, group=COOKING_SESSION_GROUP, event=escape_event)

    def _execute_cook_sync(self, uid: str, steps: list[tuple[str, str]]) -> str:
        with farm_db.get_farm_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            profile, _, _ = farm_db.settle_user_farm(conn, uid)
            unlocked_tools = set(profile["tools"])

            missing_tools = {COOKING_TOOLS[tid].name for _, tid in steps if tid not in unlocked_tools}
            if missing_tools:
                conn.commit()
                return f"🔒 해금되지 않은 도구입니다: {', '.join(sorted(missing_tools))} (`손목걸고 요리상점`에서 해금)"

            needed = Counter(cid for cid, _ in steps)
            inv_map = farm_db.get_crop_totals(conn, uid, include_ruined=False)
            lacking = [
                f"{CROPS[cid].name}({inv_map.get(cid, 0)}/{cnt})"
                for cid, cnt in needed.items()
                if inv_map.get(cid, 0) < cnt
            ]
            if lacking:
                conn.commit()
                return f"🧺 재료가 부족합니다: {', '.join(lacking)} *(망한 작물은 요리 불가)*"

            qualities: dict[str, int] = {}
            for cid, cnt in needed.items():
                res = farm_db.consume_crop_lots(conn, uid, cid, cnt, prefer="best", include_ruined=False)
                qualities[cid] = res[0] if res is not None else 0

            comm_row = conn.execute(
                "SELECT * FROM kitchen_commissions WHERE user_id = ?",
                (uid,),
            ).fetchone()
            active_rec = (
                SIGNATURE_RECIPES.get(str(comm_row["recipe_id"]))
                if comm_row is not None
                else None
            )
            rep_lv = int(profile["upgrades"].get("wholesale_rep", 0))
            hint_lv = int(profile["upgrades"].get("hint_master", 0))

            result = evaluate_cooking(
                steps,
                qualities,
                active_commission=active_rec,
                wholesale_rep_lv=rep_lv,
            )

            lines: list[str] = []
            step_preview = " → ".join(
                f"{CROPS[cid].emoji}{CROPS[cid].name}({COOKING_TOOLS[tid].name})"
                for cid, tid in steps
            )
            lines.append(
                f"{result.emoji} **[{result.dish_name}]** 완성! "
                f"(가치 `{result.base_value:,}G` · 품질 `{result.quality}`)"
            )
            lines.append(f"└ 공정: {step_preview}")

            if result.tier == "signature":
                codex = list(profile["codex"])
                if result.dish_id not in codex:
                    codex.append(result.dish_id)
                    conn.execute(
                        "UPDATE farm_profile SET codex_json = ? WHERE user_id = ?",
                        (json.dumps(codex), uid),
                    )
                    lines.append("📖 **신규 시그니처 도감 등록!**")

            if result.commission_cleared and active_rec is not None:
                bonus_gold = int(round(result.base_value * 1.5))
                conn.execute(
                    "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                    (bonus_gold, uid),
                )
                conn.execute("DELETE FROM kitchen_commissions WHERE user_id = ?", (uid,))
                lines.append(f"🎉 **시그니처 의뢰 [{active_rec.name}] 대성공!** 즉시 보상 **+{bonus_gold:,}G** 지급!")
            else:
                farm_db.add_inventory_item(
                    conn,
                    uid,
                    "dish",
                    result.dish_id,
                    1,
                    quality=result.quality,
                    unit_value=result.base_value,
                    display_name=result.dish_name,
                )
                if result.commission_hint is not None and comm_row is not None:
                    hint_str = result.commission_hint.format_short(hint_lv)
                    history = json.loads(comm_row["history_json"] or "[]")
                    history.append(f"`{step_preview}` → {hint_str}")
                    conn.execute(
                        "UPDATE kitchen_commissions SET attempts = attempts + 1, history_json = ? WHERE user_id = ?",
                        (json.dumps(history[-10:]), uid),
                    )
                    lines.append(f"🔎 의뢰 판정: {hint_str}")

            conn.commit()
            return "\n".join(lines)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(KitchenCog(bot))
