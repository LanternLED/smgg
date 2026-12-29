"""농장 & 농사상점 디스코드 Cog.

명령어:
- `손목걸고 농장`: 내 밭 현황(1화면 임베드) + 심기/수확/날씨대책·비료/품종개량/칩 단축 버튼
- `손목걸고 농사상점`: 밭 확장, 수동 효율 트리, 자동화 트리, 칩→골드 일방향 환전
- `손목걸고 환전 <칩>`: 칩을 골드로 바로 환전 (일방향, 10칩 → 1골드)
"""

import asyncio
from datetime import date
import json
import time
from typing import Any

import discord
from discord.ext import commands

import farm_db
from farm_data import (
    CHIP_TO_GOLD_RATE,
    CROP_ORDER,
    CROPS,
    FARM_UPGRADES,
    FERTILIZER_CROP_COST,
    LAND_COSTS,
    MAX_PLOTS,
    format_duration,
)
from farm_engine import (
    breed_min_floor,
    breed_reroll_cost,
    calc_chip_speedup_cost,
    calc_fallow_bonus,
    compute_harvest,
    get_daily_weather,
    grade_from_stat,
    roll_breed_stats,
)
import utils


def _deduct_chips_strict(user_scores: dict[str, Any], cost: int) -> bool:
    """보유 칩이 충분할 때만 차감한다 (음수 칩으로 골드/시간 복사 방지)."""
    current = int(user_scores.get("chips", 0))
    if cost <= 0 or current < cost:
        return False
    user_scores["chips"] = current - cost
    return True


def _build_farm_embed(
    user_name: str,
    profile: dict[str, Any],
    plots: list[dict[str, Any]],
    crops_inv: list[dict[str, Any]],
    logs: list[str] | None = None,
) -> discord.Embed:
    now = time.time()
    today = date.today()
    weather = get_daily_weather(today)
    gh_lv = int(profile["upgrades"].get("greenhouse", 0))

    embed = discord.Embed(
        title=f"🌾 {user_name}님의 농장",
        color=discord.Color.green(),
    )
    weather_note = " (비닐하우스 보호 중)" if gh_lv > 0 else f" (대책: {weather.care_name} {weather.care_cost}G)"
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 🧪 **비료:** `{profile['fertilizer']}개`\n"
        f"{weather.emoji} **오늘 날씨:** `{weather.name}`{weather_note}"
    )

    plot_lines: list[str] = []
    for p in plots:
        idx = int(p["slot_idx"])
        cid = p["crop_id"]
        if cid is None:
            fallow_sec = (now - float(p["fallow_since"])) if p["fallow_since"] is not None else 0.0
            f_bonus = int(round(calc_fallow_bonus(fallow_sec, is_manual=True) * 100))
            bonus_str = f" · 휴작 +{f_bonus}%" if f_bonus > 0 else ""
            plot_lines.append(f"`{idx}번` 🟫 빈 밭 ({format_duration(fallow_sec)} 휴작{bonus_str})")
        else:
            crop = CROPS[str(cid)]
            rem = float(p["ready_at"]) - now
            tags: list[str] = []
            if p["weather_care_date"] == today.isoformat():
                tags.append("☔대책")
            if p["fertilized"]:
                tags.append("🧪비료")
            if float(p["fallow_bonus"] or 0) >= 0.05:
                tags.append(f"✨휴작+{int(round(float(p['fallow_bonus']) * 100))}%")
            tag_str = f" [{' '.join(tags)}]" if tags else ""
            if rem <= 0:
                plot_lines.append(f"`{idx}번` {crop.emoji} **{crop.name}** ✅ **수확 가능!**{tag_str}")
            else:
                plot_lines.append(
                    f"`{idx}번` {crop.emoji} **{crop.name}** ⏳ {format_duration(rem)} 남음{tag_str}"
                )

    embed.add_field(name=f"🌱 밭 현황 ({len(plots)}/{MAX_PLOTS}칸)", value="\n".join(plot_lines), inline=False)

    if crops_inv:
        inv_text = " · ".join(
            f"{CROPS[item['item_id']].emoji}{CROPS[item['item_id']].name}×{item['qty']}"
            for item in crops_inv
            if item["item_id"] in CROPS
        )
    else:
        inv_text = "보유한 작물이 없습니다."
    embed.add_field(name="🧺 수확 창고", value=inv_text[:1000], inline=False)

    if logs:
        embed.add_field(name="📋 최근 정산", value="\n".join(logs[-5:]), inline=False)

    embed.set_footer(text="상점·업그레이드: 손목걸고 농사상점 | 요리: 손목걸고 주방")
    return embed


class PlantCropSelect(discord.ui.Select):
    def __init__(self, user_id: int, category: str) -> None:
        self.user_id = user_id
        options: list[discord.SelectOption] = []
        for cid in CROP_ORDER:
            crop = CROPS[cid]
            if crop.category != category:
                continue
            options.append(
                discord.SelectOption(
                    label=f"{crop.name} ({format_duration(crop.grow_seconds)})",
                    value=cid,
                    emoji=crop.emoji,
                    description=f"씨앗 {crop.seed_cost}G · 기본 수확 {crop.base_yield}개 (개당 {crop.base_price}G)",
                )
            )
        super().__init__(
            placeholder="심을 작물을 선택하세요 (빈 밭에 자동 배정)",
            options=options[:25],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        crop_id = self.values[0]

        def _do_plant() -> tuple[bool, str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                empty_slot = next((int(p["slot_idx"]) for p in plots if p["crop_id"] is None), None)
                if empty_slot is None:
                    conn.commit()
                    return False, "비어 있는 밭이 없습니다. 먼저 수확하거나 밭을 확장하세요.", profile, plots, []
                ok, msg = farm_db.plant_crop_in_slot(conn, str(self.user_id), empty_slot, crop_id)
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                conn.commit()
                return ok, msg, profile, plots, inv

        _, msg, profile, plots, inv = await asyncio.to_thread(_do_plant)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, [msg])
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class PlantCategoryView(discord.ui.View):
    def __init__(self, user_id: int, category: str = "short") -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.add_item(PlantCropSelect(user_id, category))

    @discord.ui.button(label="단기(1~45분)", style=discord.ButtonStyle.success, row=1)
    async def short_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "short"))

    @discord.ui.button(label="중기(1~18시간)", style=discord.ButtonStyle.primary, row=1)
    async def mid_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "mid"))

    @discord.ui.button(label="장기(1~3일)", style=discord.ButtonStyle.secondary, row=1)
    async def long_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "long"))

    @discord.ui.button(label="돌아가기", style=discord.ButtonStyle.danger, row=1)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=FarmMainView(self.user_id))


class BreedCropSelect(discord.ui.Select):
    def __init__(self, user_id: int) -> None:
        self.user_id = user_id
        options = [
            discord.SelectOption(label=CROPS[cid].name, value=cid, emoji=CROPS[cid].emoji)
            for cid in CROP_ORDER[:25]
        ]
        super().__init__(placeholder="옵션작할 작물 선택", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        cid = self.values[0]
        view = BreedActionView(self.user_id, cid)
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)


class BreedActionView(discord.ui.View):
    """RPG 장비 옵션작 스타일 품종 개량 화면."""

    def __init__(self, user_id: int, crop_id: str, locked_stat: str | None = None) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.crop_id = crop_id
        self.locked_stat = locked_stat
        self.add_item(BreedCropSelect(user_id))

    def build_embed(self, note: str = "") -> discord.Embed:
        with farm_db.get_farm_conn() as conn:
            profile = farm_db.ensure_profile(conn, str(self.user_id))
            stats = farm_db.get_breed_stats(conn, str(self.user_id), self.crop_id)
        crop = CROPS[self.crop_id]
        floor_lv = int(profile["upgrades"].get("breed_floor", 0))
        floor_val = breed_min_floor(floor_lv)
        cost = breed_reroll_cost(self.locked_stat if floor_lv >= 2 else None)

        def _fmt(key: str, label: str) -> str:
            v = stats[key]
            lock = " 🔒" if self.locked_stat == key and floor_lv >= 2 else ""
            return f"**{label}:** `{v}` ({grade_from_stat(v)}급){lock}"

        embed = discord.Embed(
            title=f"🧬 품종 개량 (옵션작) — {crop.emoji} {crop.name}",
            color=discord.Color.purple(),
        )
        embed.description = (
            f"🪙 보유 골드: `{profile['gold']:,}G` · 누적 개량: `{stats['reroll_count']}회`\n"
            f"저점 보강 Lv.{floor_lv} (최소 수치 `{floor_val}`"
            f"{' · 1옵션 잠금 가능' if floor_lv >= 2 else ' · Lv.2부터 잠금 해금'})\n\n"
            f"{_fmt('taste', '맛(판매·요리 품질)')}\n"
            f"{_fmt('hardy', '튼튼함(재해 방어)')}\n"
            f"{_fmt('yield_stat', '양(수확량 증가)')}\n\n"
            f"🎲 1회 리롤 비용: `{cost}G`"
        )
        if note:
            embed.add_field(name="결과", value=note, inline=False)
        return embed

    @discord.ui.button(label="🎲 옵션 리롤", style=discord.ButtonStyle.primary, row=1)
    async def reroll_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return

        def _do_reroll() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                floor_lv = int(profile["upgrades"].get("breed_floor", 0))
                lock = self.locked_stat if floor_lv >= 2 else None
                cost = breed_reroll_cost(lock)
                if int(profile["gold"]) < cost:
                    conn.commit()
                    return f"골드가 부족합니다. (필요: {cost}G)"
                cur = farm_db.get_breed_stats(conn, str(self.user_id), self.crop_id)
                rolled = roll_breed_stats(floor_lv, cur, lock)
                conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (cost, str(self.user_id)))
                farm_db.save_breed_stats(conn, str(self.user_id), self.crop_id, rolled, cur["reroll_count"] + 1)
                conn.commit()
                return (
                    f"✨ 리롤 완료 (-{cost}G): "
                    f"맛 `{rolled['taste']}` / 튼튼함 `{rolled['hardy']}` / 양 `{rolled['yield_stat']}`"
                )

        note = await asyncio.to_thread(_do_reroll)
        embed = await asyncio.to_thread(self.build_embed, note)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔒 잠금 전환", style=discord.ButtonStyle.secondary, row=1)
    async def lock_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        order = [None, "taste", "hardy", "yield_stat"]
        idx = (order.index(self.locked_stat) + 1) % len(order)
        self.locked_stat = order[idx]
        embed = await asyncio.to_thread(self.build_embed)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="농장으로", style=discord.ButtonStyle.danger, row=1)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return

        def _load() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                conn.commit()
                return profile, plots, inv

        profile, plots, inv = await asyncio.to_thread(_load)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv)
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class FarmMainView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    @discord.ui.button(label="🌱 심기", style=discord.ButtonStyle.success, row=0)
    async def plant_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "short"))

    @discord.ui.button(label="🧺 수확", style=discord.ButtonStyle.primary, row=0)
    async def harvest_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_harvest() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
            now = time.time()
            today = date.today()
            weather = get_daily_weather(today)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                harvested_any = False
                for p in plots:
                    if p["crop_id"] is None or float(p["ready_at"]) > now:
                        continue
                    cid = str(p["crop_id"])
                    breed = farm_db.get_breed_stats(conn, str(self.user_id), cid)
                    outcome = compute_harvest(
                        cid,
                        breed_stats=breed,
                        upgrades=profile["upgrades"],
                        weather=weather,
                        weather_cared=(p["weather_care_date"] == today.isoformat()),
                        fertilized=bool(p["fertilized"]),
                        fallow_bonus=float(p["fallow_bonus"] or 0.0),
                        is_auto=False,
                    )
                    farm_db.add_inventory_item(
                        conn,
                        str(self.user_id),
                        "crop",
                        cid,
                        outcome.qty,
                        quality=outcome.quality,
                        unit_value=CROPS[cid].base_price,
                        display_name=CROPS[cid].name,
                    )
                    if outcome.upkeep_paid > 0:
                        conn.execute(
                            "UPDATE farm_profile SET gold = MAX(0, gold - ?) WHERE user_id = ?",
                            (outcome.upkeep_paid, str(self.user_id)),
                        )
                    conn.execute(
                        """
                        UPDATE farm_plots
                        SET crop_id = NULL, planted_at = NULL, ready_at = NULL,
                            fallow_since = ?, fallow_bonus = 0.0, weather_care_date = NULL, fertilized = 0
                        WHERE user_id = ? AND slot_idx = ?
                        """,
                        (now, str(self.user_id), int(p["slot_idx"])),
                    )
                    trait = f" [{outcome.special_trait}]" if outcome.special_trait else ""
                    logs.append(
                        f"✅ {p['slot_idx']}번 밭 {CROPS[cid].emoji}{CROPS[cid].name} ×{outcome.qty} "
                        f"(품질 {outcome.quality}){trait}"
                    )
                    harvested_any = True
                if not harvested_any:
                    logs.append("아직 수확할 수 있는 작물이 없습니다.")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                conn.commit()
                return profile, plots, inv, logs

        profile, plots, inv, logs = await asyncio.to_thread(_do_harvest)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="☔ 날씨대책·비료", style=discord.ButtonStyle.secondary, row=0)
    async def care_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_care() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
            today = date.today()
            weather = get_daily_weather(today)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                gh_lv = int(profile["upgrades"].get("greenhouse", 0))
                weather_lv = int(profile["upgrades"].get("weather_expert", 0))
                care_cost = max(4, weather.care_cost - weather_lv)
                cared = 0
                fertilized = 0
                gold = int(profile["gold"])
                fert_stock = int(profile["fertilizer"])

                for p in plots:
                    if p["crop_id"] is None:
                        continue
                    if gh_lv == 0 and p["weather_care_date"] != today.isoformat() and gold >= care_cost:
                        gold -= care_cost
                        conn.execute(
                            "UPDATE farm_plots SET weather_care_date = ? WHERE user_id = ? AND slot_idx = ?",
                            (today.isoformat(), str(self.user_id), int(p["slot_idx"])),
                        )
                        cared += 1
                    if not p["fertilized"] and fert_stock > 0:
                        fert_stock -= 1
                        conn.execute(
                            "UPDATE farm_plots SET fertilized = 1 WHERE user_id = ? AND slot_idx = ?",
                            (str(self.user_id), int(p["slot_idx"])),
                        )
                        fertilized += 1

                conn.execute(
                    "UPDATE farm_profile SET gold = ?, fertilizer = ? WHERE user_id = ?",
                    (gold, fert_stock, str(self.user_id)),
                )
                if cared:
                    logs.append(f"☔ {weather.care_name} {cared}칸 적용 (-{cared * care_cost}G)")
                if fertilized:
                    logs.append(f"🧪 만능 비료 {fertilized}칸 살포!")
                if not cared and not fertilized:
                    logs.append("적용할 날씨 대책이나 보유 비료가 없습니다.")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                conn.commit()
                return profile, plots, inv, logs

        profile, plots, inv, logs = await asyncio.to_thread(_do_care)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🧬 품종개량", style=discord.ButtonStyle.secondary, row=0)
    async def breed_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        view = BreedActionView(self.user_id, CROP_ORDER[0])
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="⚡ 칩 가속(1초=1칩)", style=discord.ButtonStyle.danger, row=0)
    async def speedup_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        now = time.time()

        def _find_shortest() -> tuple[int, str, float] | None:
            with farm_db.get_farm_conn() as conn:
                _, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now)
                growing = [
                    (int(p["slot_idx"]), str(p["crop_id"]), float(p["ready_at"]) - now)
                    for p in plots
                    if p["crop_id"] is not None and float(p["ready_at"]) > now
                ]
                conn.commit()
                if not growing:
                    return None
                return min(growing, key=lambda item: item[2])

        target = await asyncio.to_thread(_find_shortest)
        if target is None:
            await interaction.response.send_message("가속할 성장 중인 작물이 없습니다.", ephemeral=True)
            return

        slot_idx, cid, rem = target
        cost = calc_chip_speedup_cost(rem)
        _, ok = await utils.update_user(self.user_id, lambda st: _deduct_chips_strict(st, cost))
        if not ok:
            await interaction.response.send_message(
                f"칩이 부족합니다! ({slot_idx}번 밭 {CROPS[cid].name} 즉시 완료: `{cost:,}칩` 필요)",
                ephemeral=True,
            )
            return

        def _finish_slot() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE farm_plots SET ready_at = ? WHERE user_id = ? AND slot_idx = ?",
                    (time.time() - 1, str(self.user_id), slot_idx),
                )
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                conn.commit()
                return profile, plots, inv

        profile, plots, inv = await asyncio.to_thread(_finish_slot)
        log = f"⚡ {slot_idx}번 밭 {CROPS[cid].name} 즉시 성장 완료! (-{cost:,}칩)"
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, [log])
        await interaction.response.edit_message(embed=embed, view=self)


class FarmShopUpgradeSelect(discord.ui.Select):
    def __init__(self, user_id: int, profile: dict[str, Any]) -> None:
        self.user_id = user_id
        options: list[discord.SelectOption] = []

        next_plot = int(profile["plots_unlocked"]) + 1
        if next_plot <= MAX_PLOTS:
            cost = LAND_COSTS[next_plot]
            options.append(
                discord.SelectOption(
                    label=f"밭 확장 ({next_plot}칸 해금)",
                    value="land_expand",
                    emoji="🟫",
                    description=f"비용: {cost:,}G",
                )
            )

        for uid_key, udef in FARM_UPGRADES.items():
            lv = int(profile["upgrades"].get(uid_key, 0))
            if lv >= udef.max_level:
                continue
            cost = udef.costs[lv]
            prefix = "[수동]" if udef.tree == "manual" else "[자동]"
            options.append(
                discord.SelectOption(
                    label=f"{prefix} {udef.name} Lv.{lv + 1}",
                    value=f"upg:{uid_key}",
                    description=f"{cost:,}G · {udef.summary[:70]}",
                )
            )

        if not options:
            options.append(discord.SelectOption(label="모든 업그레이드 완료!", value="none"))

        super().__init__(placeholder="구매할 농사 업그레이드를 선택하세요", options=options[:25])

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 구매할 수 있습니다.", ephemeral=True)
            return
        choice = self.values[0]
        if choice == "none":
            await interaction.response.send_message("이미 모든 업그레이드를 마쳤습니다.", ephemeral=True)
            return

        def _buy() -> tuple[str, dict[str, Any]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                gold = int(profile["gold"])
                if choice == "land_expand":
                    nxt = int(profile["plots_unlocked"]) + 1
                    if nxt > MAX_PLOTS:
                        conn.commit()
                        return "이미 최대 밭 크기입니다.", profile
                    cost = LAND_COSTS[nxt]
                    if gold < cost:
                        conn.commit()
                        return f"골드가 부족합니다. (필요: {cost:,}G)", profile
                    conn.execute(
                        "UPDATE farm_profile SET gold = gold - ?, plots_unlocked = ? WHERE user_id = ?",
                        (cost, nxt, str(self.user_id)),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO farm_plots (user_id, slot_idx, fallow_since) VALUES (?, ?, ?)",
                        (str(self.user_id), nxt, time.time()),
                    )
                    profile = farm_db.ensure_profile(conn, str(self.user_id))
                    conn.commit()
                    return f"🎉 {nxt}번 밭을 해금했습니다! (-{cost:,}G)", profile

                upg_id = choice.split(":", 1)[1]
                udef = FARM_UPGRADES[upg_id]
                upgrades = dict(profile["upgrades"])
                lv = int(upgrades.get(upg_id, 0))
                if lv >= udef.max_level:
                    conn.commit()
                    return "이미 최대 레벨입니다.", profile
                cost = udef.costs[lv]
                if gold < cost:
                    conn.commit()
                    return f"골드가 부족합니다. (필요: {cost:,}G)", profile
                upgrades[upg_id] = lv + 1
                conn.execute(
                    "UPDATE farm_profile SET gold = gold - ?, upgrades_json = ? WHERE user_id = ?",
                    (cost, json.dumps(upgrades), str(self.user_id)),
                )
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                conn.commit()
                return f"✅ **{udef.name} Lv.{lv + 1}** 구매 완료! (-{cost:,}G)", profile

        msg, profile = await asyncio.to_thread(_buy)
        view = FarmShopView(self.user_id, profile)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, msg)
        await interaction.response.edit_message(embed=embed, view=view)


def _build_farm_shop_embed(user_name: str, profile: dict[str, Any], note: str = "") -> discord.Embed:
    embed = discord.Embed(title=f"🏪 {user_name}님의 농사상점", color=discord.Color.gold())
    embed.description = (
        f"🪙 **보유 골드:** `{profile['gold']:,}G` · 🟫 **밭:** `{profile['plots_unlocked']}/{MAX_PLOTS}칸`\n"
        f"💱 칩 환전: `손목걸고 환전 <칩수량>` ({CHIP_TO_GOLD_RATE}칩 → 1G, 일방향)"
    )
    manual_lines = []
    auto_lines = []
    for uid_key, udef in FARM_UPGRADES.items():
        lv = int(profile["upgrades"].get(uid_key, 0))
        nxt = f"{udef.costs[lv]:,}G" if lv < udef.max_level else "MAX"
        line = f"• **{udef.name}** `Lv.{lv}/{udef.max_level}` (다음: {nxt})\n  └ {udef.summary}"
        if udef.tree == "manual":
            manual_lines.append(line)
        else:
            auto_lines.append(line)

    embed.add_field(name="✋ 수동 효율 트리", value="\n".join(manual_lines), inline=False)
    embed.add_field(name="🤖 자동화 트리", value="\n".join(auto_lines), inline=False)
    if note:
        embed.add_field(name="📢 안내", value=note, inline=False)
    return embed


class FarmShopView(discord.ui.View):
    def __init__(self, user_id: int, profile: dict[str, Any]) -> None:
        super().__init__(timeout=180)
        self.user_id = user_id
        self.add_item(FarmShopUpgradeSelect(user_id, profile))

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    @discord.ui.button(label="🧪 잉여 작물→비료(3개)", style=discord.ButtonStyle.success, row=1)
    async def craft_fert_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _craft() -> tuple[str, dict[str, Any]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                # 품질이 가장 낮거나 단가가 싼 작물부터 3개 분쇄
                inv_sorted = sorted(inv, key=lambda x: (int(x["avg_quality"]), int(x["unit_value"])))
                target = next((x for x in inv_sorted if int(x["qty"]) >= FERTILIZER_CROP_COST), None)
                if target is None:
                    profile = farm_db.ensure_profile(conn, str(self.user_id))
                    conn.commit()
                    return f"동일 작물 {FERTILIZER_CROP_COST}개 이상이 필요합니다.", profile
                cid = str(target["item_id"])
                farm_db.consume_inventory_item(conn, str(self.user_id), "crop", cid, FERTILIZER_CROP_COST)
                conn.execute(
                    "UPDATE farm_profile SET fertilizer = fertilizer + 1 WHERE user_id = ?",
                    (str(self.user_id),),
                )
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                conn.commit()
                return f"🧪 {CROPS[cid].name} {FERTILIZER_CROP_COST}개를 갈아 **만능 비료 1개** 제작!", profile

        msg, profile = await asyncio.to_thread(_craft)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile))

    @discord.ui.button(label="💰 작물 전량 도매", style=discord.ButtonStyle.secondary, row=1)
    async def sell_crops_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _sell() -> tuple[str, dict[str, Any]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                total_gold = 0
                total_qty = 0
                for item in inv:
                    cid = str(item["item_id"])
                    if cid not in CROPS:
                        continue
                    qty = int(item["qty"])
                    quality = int(item["avg_quality"])
                    price = int(round(CROPS[cid].base_price * (1.0 + (quality / 100.0) * 0.35)))
                    total_gold += price * qty
                    total_qty += qty
                    conn.execute(
                        "DELETE FROM farm_inventory WHERE user_id = ? AND item_type = 'crop' AND item_id = ?",
                        (str(self.user_id), cid),
                    )
                if total_qty > 0:
                    conn.execute(
                        "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                        (total_gold, str(self.user_id)),
                    )
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                conn.commit()
                if total_qty == 0:
                    return "판매할 작물이 없습니다.", profile
                return f"💰 작물 {total_qty}개 도매 판매 완료! **+{total_gold:,}G**", profile

        msg, profile = await asyncio.to_thread(_sell)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile))


class FarmCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        farm_db.init_farm_db()

    @commands.command(name="농장")
    async def farm_cmd(self, ctx: commands.Context) -> None:
        def _load() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(ctx.author.id))
                inv = farm_db.get_inventory(conn, str(ctx.author.id), "crop")
                conn.commit()
                return profile, plots, inv, logs

        profile, plots, inv, logs = await asyncio.to_thread(_load)
        embed = _build_farm_embed(ctx.author.display_name, profile, plots, inv, logs)
        await ctx.send(embed=embed, view=FarmMainView(ctx.author.id))

    @commands.command(name="농사상점")
    async def farm_shop_cmd(self, ctx: commands.Context) -> None:
        def _load() -> dict[str, Any]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, _, _ = farm_db.settle_user_farm(conn, str(ctx.author.id))
                conn.commit()
                return profile

        profile = await asyncio.to_thread(_load)
        embed = _build_farm_shop_embed(ctx.author.display_name, profile)
        await ctx.send(embed=embed, view=FarmShopView(ctx.author.id, profile))

    @commands.command(name="환전")
    async def exchange_cmd(self, ctx: commands.Context, chips: int = 0) -> None:
        if chips < CHIP_TO_GOLD_RATE:
            await ctx.send(
                f"최소 `{CHIP_TO_GOLD_RATE}칩` 이상 입력해 주세요. "
                f"(환율: `{CHIP_TO_GOLD_RATE}칩 → 1G`, 일방향 환전)"
            )
            return
        gold_gain = chips // CHIP_TO_GOLD_RATE
        actual_chips = gold_gain * CHIP_TO_GOLD_RATE

        user_scores, ok = await utils.update_user(
            ctx.author.id,
            lambda st: _deduct_chips_strict(st, actual_chips),
        )
        if not ok:
            await ctx.send(
                f"보유 칩이 부족합니다. (보유: `{user_scores.get('chips', 0):,}칩`, 필요: `{actual_chips:,}칩`)"
            )
            return

        def _add_gold() -> int:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                farm_db.ensure_profile(conn, str(ctx.author.id))
                conn.execute(
                    "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                    (gold_gain, str(ctx.author.id)),
                )
                row = conn.execute(
                    "SELECT gold FROM farm_profile WHERE user_id = ?",
                    (str(ctx.author.id),),
                ).fetchone()
                conn.commit()
                return int(row["gold"])

        new_gold = await asyncio.to_thread(_add_gold)
        await ctx.send(
            f"💱 **{actual_chips:,}칩 → 🪙 {gold_gain:,}G** 일방향 환전 완료!\n"
            f"(남은 칩: `{user_scores['chips']:,}` · 보유 골드: `{new_gold:,}G`)"
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FarmCog(bot))
