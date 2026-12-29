"""농장 & 농사상점 & 24시간 경매장 출품 & 수확 알람 디스코드 Cog."""

import asyncio
from collections import defaultdict
from datetime import date
import json
import logging
import time
from typing import Any

import discord
from discord.ext import commands, tasks

import farm_db
from farm_data import (
    AUTO_DELETE_SECONDS,
    CROP_ORDER,
    CROPS,
    FARM_UPGRADES,
    FERTILIZER_CROP_COST,
    MAX_PLOTS,
    auction_bundle_capacity,
    format_duration,
    land_expand_cost,
)
from farm_engine import (
    breed_min_floor,
    breed_reroll_cost,
    calc_auction_unsold_rate,
    calc_chip_speedup_cost,
    calc_effective_grow_seconds,
    calc_fallow_bonus,
    calc_plot_spoil_stage,
    compute_harvest,
    get_daily_weather,
    grade_from_stat,
    roll_breed_stats,
)
import utils

logger = logging.getLogger(__name__)


def _deduct_chips_strict(user_scores: dict[str, Any], cost: int) -> bool:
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
    breeds: dict[str, dict[str, int]],
    logs: list[str] | None = None,
) -> discord.Embed:
    now = time.time()
    today = date.today()
    weather = get_daily_weather(today)
    gh_lv = int(profile["upgrades"].get("greenhouse", 0))
    alarm_str = "🔔 ON" if profile.get("alarm_enabled") else "🔕 OFF"

    embed = discord.Embed(title=f"🌾 {user_name}님의 농장", color=discord.Color.green())
    weather_note = f" (비닐하우스 Lv.{gh_lv} 보호)" if gh_lv > 0 else f" (대책: {weather.care_name} {weather.care_cost}G)"
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 🧪 **비료:** `{profile['fertilizer']}개` · **수확 알람:** `{alarm_str}`\n"
        f"{weather.emoji} **오늘 날씨:** `{weather.name}`{weather_note}"
    )

    empty_count = 0
    max_fallow_pct = 0
    crop_groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"fresh": 0, "wilted": 0, "fert": 0, "growing": 0, "min_ready_at": float("inf")}
    )

    for p in plots:
        cid = p["crop_id"]
        if cid is None:
            empty_count += 1
            f_sec = (now - float(p["fallow_since"])) if p["fallow_since"] is not None else 0.0
            max_fallow_pct = max(max_fallow_pct, int(round(calc_fallow_bonus(f_sec, is_manual=True) * 100)))
            continue
        cid_s = str(cid)
        ready_at = float(p["ready_at"])
        grp = crop_groups[cid_s]
        if ready_at > now:
            grp["growing"] += 1
            grp["min_ready_at"] = min(grp["min_ready_at"], ready_at)
        else:
            hardy = int(breeds.get(cid_s, {}).get("hardy", 0))
            grow_sec = calc_effective_grow_seconds(cid_s, profile["upgrades"])
            stage = calc_plot_spoil_stage(grow_sec, ready_at, now, hardy)
            if stage == "fresh":
                grp["fresh"] += 1
            elif stage == "wilted":
                grp["wilted"] += 1
            else:
                grp["fert"] += 1

    lines: list[str] = []
    if empty_count > 0:
        f_txt = f" · 최대 휴작 +{max_fallow_pct}%" if max_fallow_pct > 0 else ""
        lines.append(f"🟫 **빈 밭** `{empty_count}칸`{f_txt}")

    for cid_s, grp in crop_groups.items():
        crop = CROPS[cid_s]
        total = grp["fresh"] + grp["wilted"] + grp["fert"] + grp["growing"]
        parts: list[str] = []
        if grp["fresh"]:
            parts.append(f"✅수확 {grp['fresh']}")
        if grp["wilted"]:
            parts.append(f"🥀시듦 {grp['wilted']}")
        if grp["fert"]:
            parts.append(f"🧪비료행 {grp['fert']}")
        if grp["growing"]:
            ts = int(grp["min_ready_at"])
            # 디스코드 네이티브 타임스탬프로 표시 → 메시지 갱신 없이 클라이언트에서 실시간 카운트다운
            parts.append(f"⏳성장 {grp['growing']} (<t:{ts}:R>)")
        lines.append(f"{crop.emoji} **{crop.name}** `{total}칸` — {' · '.join(parts)}")

    embed.add_field(
        name=f"🌱 밭 현황 ({len(plots)}/{MAX_PLOTS}칸)",
        value="\n".join(lines)[:1020] or "밭 정보가 없습니다.",
        inline=False,
    )

    if crops_inv:
        lot_lines = []
        for lot in crops_inv[:10]:
            cid = str(lot["crop_id"])
            if cid not in CROPS:
                continue
            f_icon = "✨" if lot["freshness"] == "fresh" else "🥀"
            d_short = str(lot["harvest_date"])[5:]  # MM-DD
            lot_lines.append(
                f"{CROPS[cid].emoji}{CROPS[cid].name}×{lot['qty']} "
                f"[{f_icon}맛{lot['taste']}·강{lot['hardy']}·{d_short}]"
            )
        if len(crops_inv) > 10:
            lot_lines.append(f"… 외 {len(crops_inv) - 10}개 로트")
        inv_text = "\n".join(lot_lines)
    else:
        inv_text = "보유한 작물이 없습니다."
    embed.add_field(name="🧺 수확 창고", value=inv_text[:1000], inline=False)

    if logs:
        embed.add_field(name="📋 최근 정산", value="\n".join(logs[-5:])[:1000], inline=False)

    embed.set_footer(text="상점·경매장 출품: 손목걸고 농사상점 | 요리: 손목걸고 주방 (10분 뒤 자동 삭제)")
    return embed


def _load_farm_state_sync(
    user_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str]]:
    with farm_db.get_farm_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        profile, plots, logs = farm_db.settle_user_farm(conn, str(user_id))
        inv = farm_db.get_inventory(conn, str(user_id), "crop")
        breeds = {cid: farm_db.get_breed_stats(conn, str(user_id), cid) for cid in CROP_ORDER}
        conn.commit()
        return profile, plots, inv, breeds, logs


# ── 심기 View (일괄 / 절반 / 1칸 + 단기/중기/장기 탭) ────────────────
class PlantCropSelect(discord.ui.Select):
    def __init__(self, user_id: int, category: str, mode: str) -> None:
        self.user_id = user_id
        self.category = category
        self.mode = mode
        mode_label = {"all": "일괄", "half": "절반", "one": "1칸"}[mode]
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
                    description=f"씨앗 {crop.seed_cost}G · 기본 {crop.base_yield}개 (개당 {crop.base_price}G)",
                )
            )
        super().__init__(
            placeholder=f"[{mode_label} 심기] 심을 작물을 선택하세요",
            options=options[:25],
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        crop_id = self.values[0]

        def _do_plant() -> tuple[
            str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]]
        ]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                empty_n = sum(1 for p in plots if p["crop_id"] is None)
                if empty_n == 0:
                    msg = "비어 있는 밭이 없습니다."
                else:
                    if self.mode == "all":
                        cnt = empty_n
                    elif self.mode == "half":
                        cnt = max(1, empty_n // 2)
                    else:
                        cnt = 1
                    _, msg = farm_db.plant_crops_batch(conn, str(self.user_id), crop_id, cnt)
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id))
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()
                return msg, profile, plots, inv, breeds

        msg, profile, plots, inv, breeds = await asyncio.to_thread(_do_plant)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, [msg])
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class PlantCategoryView(discord.ui.View):
    def __init__(self, user_id: int, category: str = "short", mode: str = "all") -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        self.category = category
        self.mode = mode
        self.add_item(PlantCropSelect(user_id, category, mode))

    @discord.ui.button(label="일괄 심기", style=discord.ButtonStyle.success, row=1)
    async def mode_all_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, self.category, "all"))

    @discord.ui.button(label="절반 심기", style=discord.ButtonStyle.primary, row=1)
    async def mode_half_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, self.category, "half"))

    @discord.ui.button(label="1칸 심기", style=discord.ButtonStyle.secondary, row=1)
    async def mode_one_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, self.category, "one"))

    @discord.ui.button(label="단기(1~45분)", style=discord.ButtonStyle.secondary, row=2)
    async def short_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "short", self.mode))

    @discord.ui.button(label="중기(1~18시간)", style=discord.ButtonStyle.secondary, row=2)
    async def mid_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "mid", self.mode))

    @discord.ui.button(label="장기(1~3일)", style=discord.ButtonStyle.secondary, row=2)
    async def long_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "long", self.mode))

    @discord.ui.button(label="돌아가기", style=discord.ButtonStyle.danger, row=2)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=FarmMainView(self.user_id))


# ── 품종 개량 (0/0/0 → 100/100/100 단계형 개량) ──────────────────
class BreedCropSelect(discord.ui.Select):
    def __init__(self, user_id: int) -> None:
        self.user_id = user_id
        options = [
            discord.SelectOption(label=CROPS[cid].name, value=cid, emoji=CROPS[cid].emoji)
            for cid in CROP_ORDER[:25]
        ]
        super().__init__(placeholder="개량할 작물 선택", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        view = BreedActionView(self.user_id, self.values[0])
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)


class BreedActionView(discord.ui.View):
    def __init__(self, user_id: int, crop_id: str, locked_stat: str | None = None) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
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
        active_lock = self.locked_stat if floor_lv >= 2 else None
        cost = breed_reroll_cost(stats, active_lock)

        def _fmt(key: str, label: str) -> str:
            v = stats[key]
            lock = " 🔒" if active_lock == key else ""
            return f"**{label}:** `{v}/100` ({grade_from_stat(v)}급){lock}"

        embed = discord.Embed(
            title=f"🧬 품종 개량 연구 — {crop.emoji} {crop.name}",
            color=discord.Color.purple(),
        )
        embed.description = (
            f"🪙 보유 골드: `{profile['gold']:,}G` · 누적 연구: `{stats['reroll_count']}회`\n"
            f"저점 보강 Lv.{floor_lv} (최소 유지 `{floor_val}`"
            f"{' · 1옵션 잠금 가능' if floor_lv >= 2 else ' · Lv.2부터 잠금 해금'})\n\n"
            f"{_fmt('taste', '맛(요리·판매 품질)')}\n"
            f"{_fmt('hardy', '강인함(시듦 유예 2~5배 · 유찰 보호 50~100%)')}\n"
            f"{_fmt('yield_stat', '양(수확량 증가)')}\n\n"
            f"🔬 1회 개량 비용: `{cost:,}G` (0→100 단계적 성장, 고수치일수록 난이도·비용 상승)"
        )
        if note:
            embed.add_field(name="연구 결과", value=note, inline=False)
        return embed

    @discord.ui.button(label="🔬 품종 개량 시도", style=discord.ButtonStyle.primary, row=1)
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
                cur = farm_db.get_breed_stats(conn, str(self.user_id), self.crop_id)
                cost = breed_reroll_cost(cur, lock)
                if int(profile["gold"]) < cost:
                    conn.commit()
                    return f"골드가 부족합니다. (필요: {cost:,}G)"
                rolled = roll_breed_stats(floor_lv, cur, lock)
                conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (cost, str(self.user_id)))
                farm_db.save_breed_stats(conn, str(self.user_id), self.crop_id, rolled, cur["reroll_count"] + 1)
                conn.commit()

                def _diff(k: str) -> str:
                    d = rolled[k] - cur[k]
                    if d > 0:
                        return f"{rolled[k]}(+{d})"
                    if d < 0:
                        return f"{rolled[k]}({d})"
                    return f"{rolled[k]}"

                return (
                    f"🔬 개량 완료 (-{cost:,}G): "
                    f"맛 `{_diff('taste')}` / 강인함 `{_diff('hardy')}` / 양 `{_diff('yield_stat')}`"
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
        self.locked_stat = order[(order.index(self.locked_stat) + 1) % len(order)]
        embed = await asyncio.to_thread(self.build_embed)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="농장으로", style=discord.ButtonStyle.danger, row=1)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        profile, plots, inv, breeds, _ = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds)
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class FarmMainView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        # 메시지 자동 회수(10분)와 동일한 timeout으로 설정해 '상호작용 실패' 방지
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id

    @discord.ui.button(label="🌱 심기", style=discord.ButtonStyle.success, row=0)
    async def plant_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.edit_message(view=PlantCategoryView(self.user_id, "short", "all"))

    @discord.ui.button(label="🧺 일괄 수확", style=discord.ButtonStyle.primary, row=0)
    async def harvest_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_harvest() -> tuple[
            dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str]
        ]:
            now = time.time()
            today = date.today()
            weather = get_daily_weather(today)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                fresh_totals: dict[str, int] = defaultdict(int)
                wilted_totals: dict[str, int] = defaultdict(int)
                fert_gained = 0
                upkeep_total = 0

                for p in plots:
                    if p["crop_id"] is None or float(p["ready_at"]) > now:
                        continue
                    cid = str(p["crop_id"])
                    breed = farm_db.get_breed_stats(conn, str(self.user_id), cid)
                    grow_sec = calc_effective_grow_seconds(cid, profile["upgrades"])
                    spoil = calc_plot_spoil_stage(grow_sec, float(p["ready_at"]), now, breed["hardy"])

                    outcome = compute_harvest(
                        cid,
                        breed_stats=breed,
                        upgrades=profile["upgrades"],
                        weather=weather,
                        weather_cared=(p["weather_care_date"] == today.isoformat()),
                        fertilized=bool(p["fertilized"]),
                        fallow_bonus=float(p["fallow_bonus"] or 0.0),
                        is_auto=False,
                        spoil_stage=spoil,
                    )
                    upkeep_total += outcome.upkeep_paid
                    fert_gained += outcome.fertilizer_gained
                    if outcome.qty > 0:
                        farm_db.add_crop_lot(
                            conn,
                            str(self.user_id),
                            cid,
                            outcome.qty,
                            taste=outcome.quality,
                            hardy=outcome.hardy,
                            freshness="wilted" if spoil == "wilted" else "fresh",
                            harvest_date=today.isoformat(),
                        )
                        if spoil == "wilted":
                            wilted_totals[cid] += outcome.qty
                        else:
                            fresh_totals[cid] += outcome.qty

                    conn.execute(
                        """
                        UPDATE farm_plots
                        SET crop_id = NULL, planted_at = NULL, ready_at = NULL,
                            fallow_since = ?, fallow_bonus = 0.0, weather_care_date = NULL,
                            fertilized = 0, alarm_sent = 0
                        WHERE user_id = ? AND slot_idx = ?
                        """,
                        (now, str(self.user_id), int(p["slot_idx"])),
                    )

                if upkeep_total > 0 or fert_gained > 0:
                    conn.execute(
                        "UPDATE farm_profile SET gold = MAX(0, gold - ?), "
                        "fertilizer = fertilizer + ? WHERE user_id = ?",
                        (upkeep_total, fert_gained, str(self.user_id)),
                    )

                if fresh_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in fresh_totals.items())
                    logs.append(f"✅ 신선 수확: {summary}")
                if wilted_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in wilted_totals.items())
                    logs.append(f"🥀 시든 작물 수확(1차 유예 초과): {summary}")
                if fert_gained > 0:
                    logs.append(f"🧪 과숙 작물(2차 유예 초과) → 만능 비료 +{fert_gained}개 회수!")
                if not fresh_totals and not wilted_totals and fert_gained == 0:
                    logs.append("아직 수확할 수 있는 작물이 없습니다.")

                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()
                return profile, plots, inv, breeds, logs

        profile, plots, inv, breeds, logs = await asyncio.to_thread(_do_harvest)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="☔ 일괄 대책·비료", style=discord.ButtonStyle.secondary, row=0)
    async def care_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_care() -> tuple[
            dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str]
        ]:
            today = date.today()
            weather = get_daily_weather(today)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                gh_lv = int(profile["upgrades"].get("greenhouse", 0))
                weather_lv = int(profile["upgrades"].get("weather_expert", 0))
                care_cost = max(3, weather.care_cost - min(8, weather_lv // 5))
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
                    logs.append(f"☔ {weather.care_name} {cared}칸 적용 (-{cared * care_cost:,}G)")
                if fertilized:
                    logs.append(f"🧪 만능 비료 {fertilized}칸 살포!")
                if not cared and not fertilized:
                    logs.append("적용할 날씨 대책이나 보유 비료가 없습니다.")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()
                return profile, plots, inv, breeds, logs

        profile, plots, inv, breeds, logs = await asyncio.to_thread(_do_care)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🧬 품종개량 (준비중)", style=discord.ButtonStyle.secondary, row=0, disabled=True)
    async def breed_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        view = BreedActionView(self.user_id, CROP_ORDER[0])
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="⚡ 칩 가속(1초=1칩)", style=discord.ButtonStyle.danger, row=1)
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
                return min(growing, key=lambda item: item[2]) if growing else None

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

        def _finish_slot() -> None:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE farm_plots SET ready_at = ?, alarm_sent = 1 WHERE user_id = ? AND slot_idx = ?",
                    (time.time() - 1, str(self.user_id), slot_idx),
                )
                conn.commit()

        await asyncio.to_thread(_finish_slot)
        profile, plots, inv, breeds, _ = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        log = f"⚡ {slot_idx}번 밭 {CROPS[cid].name} 즉시 성장 완료! (-{cost:,}칩)"
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, [log])
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔔 수확 알람 ON/OFF", style=discord.ButtonStyle.secondary, row=1)
    async def alarm_toggle_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        ch_id = str(interaction.channel_id) if interaction.channel_id else None

        def _toggle() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                new_state = 0 if profile.get("alarm_enabled") else 1
                conn.execute(
                    "UPDATE farm_profile SET alarm_enabled = ?, alarm_channel_id = ? WHERE user_id = ?",
                    (new_state, ch_id, str(self.user_id)),
                )
                conn.commit()
                if new_state:
                    return "🔔 **수확 완료 알람 ON!** 작물이 다 자라면 이 채널로 알려드립니다. (10분 뒤 자동 삭제)"
                return "🔕 **수확 완료 알람 OFF**로 전환했습니다."

        msg = await asyncio.to_thread(_toggle)
        profile, plots, inv, breeds, _ = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, [msg])
        await interaction.response.edit_message(embed=embed, view=self)


# ── 농사상점 + 24시간 경매장 출품 ─────────────────────────────────
def _load_shop_state_sync(
    user_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    with farm_db.get_farm_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        profile, _, logs = farm_db.settle_user_farm(conn, str(user_id))
        inv = farm_db.get_inventory(conn, str(user_id), "crop")
        listings = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM auction_listings WHERE seller_id = ? AND status = 'open' ORDER BY listing_id",
                (str(user_id),),
            ).fetchall()
        ]
        conn.commit()
        return profile, inv, listings, logs


def _build_farm_shop_embed(
    user_name: str,
    profile: dict[str, Any],
    listings: list[dict[str, Any]],
    note: str = "",
) -> discord.Embed:
    now = time.time()
    plots_n = int(profile["plots_unlocked"])
    bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
    next_land_txt = f"{land_expand_cost(plots_n):,}G" if plots_n < MAX_PLOTS else "MAX"

    embed = discord.Embed(title=f"🏪 {user_name}님의 농사상점 & 경매장 출품", color=discord.Color.gold())
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 🟫 **밭:** `{plots_n}/{MAX_PLOTS}칸` (다음: `{next_land_txt}`)\n"
        f"📦 **경매 출품 묶음:** 최대 `{bundle_cap}개/묶음` (24시간 등록 · 미판매 시 강인함 50~100% 정산)"
    )

    manual_lines, auto_lines = [], []
    for uid_key, udef in FARM_UPGRADES.items():
        if uid_key == "breed_floor":
            manual_lines.append(f"• **{udef.name}** `(준비중)`")
            continue
        lv = int(profile["upgrades"].get(uid_key, 0))
        nxt = f"{udef.cost_for_next(lv):,}G" if lv < udef.max_level else "MAX"
        line = f"• **{udef.name}** `Lv.{lv}/{udef.max_level}` (다음: `{nxt}`)\n  └ {udef.summary}"
        if udef.tree == "manual":
            manual_lines.append(line)
        else:
            auto_lines.append(line)

    embed.add_field(name="✋ 수동 효율 트리", value="\n".join(manual_lines), inline=False)
    embed.add_field(name="🤖 자동화 & 유통 트리", value="\n".join(auto_lines), inline=False)

    if listings:
        a_lines = []
        for row in listings[:5]:
            cid = str(row["crop_id"])
            exp_ts = int(row["expires_at"])
            rem = max(0.0, float(row["expires_at"]) - now)
            skip_chips = calc_chip_speedup_cost(rem)
            a_lines.append(
                f"• #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{row['qty']} "
                f"(개당 `{row['unit_price']}G` · 마감 <t:{exp_ts}:R> · 즉시 `{skip_chips:,}칩`)"
            )
        embed.add_field(name="🏛️ 내 경매장 출품 현황", value="\n".join(a_lines), inline=False)

    if note:
        embed.add_field(name="📢 안내", value=note, inline=False)
    embed.set_footer(text="칩은 성장 가속·경매 즉시판매·요리 긴급도매(부스터) 전용입니다 (10분 뒤 자동 삭제)")
    return embed


class AuctionListModal(discord.ui.Modal):
    def __init__(
        self,
        user_id: int,
        crop_id: str,
        max_qty: int,
        default_price: int,
        lot_id: int | None = None,
    ) -> None:
        super().__init__(title=f"🏛️ {CROPS[crop_id].name} 경매장 24시간 출품")
        self.user_id = user_id
        self.crop_id = crop_id
        self.max_qty = max_qty
        self.lot_id = lot_id

        self.qty_input: discord.ui.TextInput = discord.ui.TextInput(
            label=f"출품 수량 (최대 {max_qty}개)",
            default=str(max_qty),
            required=True,
            max_length=6,
        )
        self.price_input: discord.ui.TextInput = discord.ui.TextInput(
            label=f"개당 희망 가격 (기준가 {default_price}G)",
            default=str(default_price),
            required=True,
            max_length=8,
        )
        self.add_item(self.qty_input)
        self.add_item(self.price_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            qty = int(self.qty_input.value.strip())
            unit_price = int(self.price_input.value.strip())
        except ValueError:
            await interaction.response.send_message("숫자만 입력해 주세요.", ephemeral=True)
            return

        if qty <= 0 or qty > self.max_qty or unit_price <= 0:
            await interaction.response.send_message(
                f"수량은 `1~{self.max_qty}`, 가격은 `1G` 이상이어야 합니다.",
                ephemeral=True,
            )
            return

        def _list() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                _, msg = farm_db.create_auction_listing(
                    conn, str(self.user_id), self.crop_id, qty, unit_price, lot_id=self.lot_id
                )
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_list)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))


class AuctionCropSelect(discord.ui.Select):
    def __init__(self, user_id: int, crops_inv: list[dict[str, Any]], bundle_cap: int) -> None:
        self.user_id = user_id
        self.bundle_cap = bundle_cap
        self.lot_map = {
            str(lot["lot_id"]): lot for lot in crops_inv if str(lot["crop_id"]) in CROPS
        }
        options: list[discord.SelectOption] = []
        for lid, lot in list(self.lot_map.items())[:25]:
            cid = str(lot["crop_id"])
            qty = int(lot["qty"])
            f_str = "신선" if lot["freshness"] == "fresh" else "시듦"
            d_short = str(lot["harvest_date"])[5:]
            options.append(
                discord.SelectOption(
                    label=f"{CROPS[cid].name}×{qty} ({f_str}·맛{lot['taste']}·강{lot['hardy']})",
                    value=lid,
                    emoji=CROPS[cid].emoji,
                    description=f"수확 {d_short} · 최대 {min(qty, bundle_cap)}개 묶음 · 기준가 {CROPS[cid].base_price}G",
                )
            )
        if not options:
            options.append(discord.SelectOption(label="출품할 작물이 없습니다", value="none"))
        super().__init__(placeholder="🏛️ 경매장에 24시간 출품할 작물 로트 선택", options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 출품할 수 있습니다.", ephemeral=True)
            return
        lid = self.values[0]
        if lid == "none" or lid not in self.lot_map:
            await interaction.response.send_message("출품할 작물이 없습니다.", ephemeral=True)
            return
        lot = self.lot_map[lid]
        cid = str(lot["crop_id"])
        max_q = min(int(lot["qty"]), self.bundle_cap)
        modal = AuctionListModal(self.user_id, cid, max_q, CROPS[cid].base_price, lot_id=int(lid))
        await interaction.response.send_modal(modal)


class FarmShopUpgradeSelect(discord.ui.Select):
    def __init__(self, user_id: int, profile: dict[str, Any]) -> None:
        self.user_id = user_id
        options: list[discord.SelectOption] = []

        plots_n = int(profile["plots_unlocked"])
        if plots_n < MAX_PLOTS:
            cost = land_expand_cost(plots_n)
            options.append(
                discord.SelectOption(
                    label=f"밭 확장 ({plots_n + 1}칸 해금)",
                    value="land_expand",
                    emoji="🟫",
                    description=f"비용: {cost:,}G",
                )
            )

        for uid_key, udef in FARM_UPGRADES.items():
            if uid_key == "breed_floor":
                continue
            lv = int(profile["upgrades"].get(uid_key, 0))
            if lv >= udef.max_level:
                continue
            cost = udef.cost_for_next(lv)
            tag = {"manual": "[수동]", "auto": "[자동]", "market": "[유통]"}.get(udef.tree, "")
            options.append(
                discord.SelectOption(
                    label=f"{tag} {udef.name} Lv.{lv + 1}",
                    value=f"upg:{uid_key}",
                    description=f"{cost:,}G · {udef.summary[:68]}",
                )
            )

        if not options:
            options.append(discord.SelectOption(label="모든 업그레이드 완료!", value="none"))
        super().__init__(placeholder="구매할 농사 업그레이드를 선택하세요", options=options[:25], row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 구매할 수 있습니다.", ephemeral=True)
            return
        choice = self.values[0]
        if choice == "none":
            await interaction.response.send_message("이미 모든 업그레이드를 마쳤습니다.", ephemeral=True)
            return

        def _buy() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                gold = int(profile["gold"])
                if choice == "land_expand":
                    cur = int(profile["plots_unlocked"])
                    if cur >= MAX_PLOTS:
                        conn.commit()
                        return "이미 최대 밭 크기(100칸)입니다."
                    cost = land_expand_cost(cur)
                    if gold < cost:
                        conn.commit()
                        return f"골드가 부족합니다. (필요: {cost:,}G)"
                    nxt = cur + 1
                    conn.execute(
                        "UPDATE farm_profile SET gold = gold - ?, plots_unlocked = ? WHERE user_id = ?",
                        (cost, nxt, str(self.user_id)),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO farm_plots (user_id, slot_idx, fallow_since) VALUES (?, ?, ?)",
                        (str(self.user_id), nxt, time.time()),
                    )
                    conn.commit()
                    return f"🎉 {nxt}번 밭을 해금했습니다! (-{cost:,}G)"

                upg_id = choice.split(":", 1)[1]
                udef = FARM_UPGRADES[upg_id]
                upgrades = dict(profile["upgrades"])
                lv = int(upgrades.get(upg_id, 0))
                if lv >= udef.max_level:
                    conn.commit()
                    return "이미 최대 레벨입니다."
                cost = udef.cost_for_next(lv)
                if gold < cost:
                    conn.commit()
                    return f"골드가 부족합니다. (필요: {cost:,}G)"
                upgrades[upg_id] = lv + 1
                conn.execute(
                    "UPDATE farm_profile SET gold = gold - ?, upgrades_json = ? WHERE user_id = ?",
                    (cost, json.dumps(upgrades), str(self.user_id)),
                )
                conn.commit()
                return f"✅ **{udef.name} Lv.{lv + 1}** 구매 완료! (-{cost:,}G)"

        msg = await asyncio.to_thread(_buy)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))


class FarmShopView(discord.ui.View):
    def __init__(self, user_id: int, profile: dict[str, Any], crops_inv: list[dict[str, Any]]) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
        self.add_item(FarmShopUpgradeSelect(user_id, profile))
        self.add_item(AuctionCropSelect(user_id, crops_inv, bundle_cap))

    @discord.ui.button(label="🧪 잉여 작물→비료(3개)", style=discord.ButtonStyle.success, row=2)
    async def craft_fert_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _craft() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                totals = farm_db.get_crop_totals(conn, str(self.user_id))
                eligible = [cid for cid, q in totals.items() if q >= FERTILIZER_CROP_COST and cid in CROPS]
                if not eligible:
                    conn.commit()
                    return f"동일 작물 {FERTILIZER_CROP_COST}개 이상이 필요합니다."
                # 시든 작물·낮은 맛·싼 작물 순으로 우선 분쇄
                lots = farm_db.get_crop_lots(conn, str(self.user_id))
                lots_worst = sorted(
                    [x for x in lots if str(x["crop_id"]) in eligible],
                    key=lambda x: (0 if x["freshness"] == "wilted" else 1, int(x["taste"]), str(x["harvest_date"])),
                )
                cid = str(lots_worst[0]["crop_id"])
                farm_db.consume_crop_lots(conn, str(self.user_id), cid, FERTILIZER_CROP_COST, prefer="worst")
                conn.execute(
                    "UPDATE farm_profile SET fertilizer = fertilizer + 1 WHERE user_id = ?",
                    (str(self.user_id),),
                )
                conn.commit()
                return f"🧪 저품질 {CROPS[cid].name} {FERTILIZER_CROP_COST}개를 갈아 **만능 비료 1개** 제작!"

        msg = await asyncio.to_thread(_craft)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))

    @discord.ui.button(label="⚡ 경매 즉시판매 (1초=1칩)", style=discord.ButtonStyle.danger, row=2)
    async def instant_sell_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        now = time.time()

        def _oldest_listing() -> dict[str, Any] | None:
            with farm_db.get_farm_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM auction_listings WHERE seller_id = ? "
                    "AND status = 'open' ORDER BY listing_id LIMIT 1",
                    (str(self.user_id),),
                ).fetchone()
                return dict(row) if row else None

        listing = await asyncio.to_thread(_oldest_listing)
        if listing is None:
            await interaction.response.send_message("진행 중인 경매 출품 묶음이 없습니다.", ephemeral=True)
            return

        rem = max(0.0, float(listing["expires_at"]) - now)
        cost = calc_chip_speedup_cost(rem)
        _, ok = await utils.update_user(self.user_id, lambda st: _deduct_chips_strict(st, cost))
        if not ok:
            await interaction.response.send_message(
                f"칩이 부족합니다! (#{listing['listing_id']} 즉시 판매: `{cost:,}칩` 필요)",
                ephemeral=True,
            )
            return

        def _settle_now() -> str:
            cid = str(listing["crop_id"])
            qty = int(listing["qty"])
            rate = calc_auction_unsold_rate(int(listing["avg_hardy"]))
            payout = max(1, int(round(CROPS[cid].base_price * qty * rate)))
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE auction_listings SET status = 'chip_sold' WHERE listing_id = ?",
                    (int(listing["listing_id"]),),
                )
                conn.execute(
                    "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                    (payout, str(self.user_id)),
                )
                conn.commit()
            return (
                f"⚡ 경매 #{listing['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
                f"즉시 정산 완료! (+{payout:,}G · -{cost:,}칩 · 보호율 {int(round(rate * 100))}%)"
            )

        msg = await asyncio.to_thread(_settle_now)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))


class FarmCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        farm_db.init_farm_db()

    async def cog_load(self) -> None:
        if not self.check_harvest_alarms.is_running():
            self.check_harvest_alarms.start()

    async def cog_unload(self) -> None:
        self.check_harvest_alarms.cancel()

    @tasks.loop(seconds=30)
    async def check_harvest_alarms(self) -> None:
        """30초마다 로컬 SQLite만 조회해 다 자란 작물 알람을 보낸다 (레이트 제한 안전)."""
        def _pop() -> list[tuple[str, str, dict[str, int]]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                due = farm_db.pop_due_harvest_alarms(conn, time.time())
                conn.commit()
                return due

        try:
            due_list = await asyncio.to_thread(_pop)
        except Exception:
            logger.exception("수확 알람 조회 중 오류 발생")
            return

        for uid, ch_id, counts in due_list:
            try:
                channel = self.bot.get_channel(int(ch_id))
                if channel is None:
                    channel = await self.bot.fetch_channel(int(ch_id))
                if not isinstance(channel, discord.abc.Messageable):
                    continue
                summary = ", ".join(
                    f"{CROPS[cid].emoji}{CROPS[cid].name} {cnt}칸"
                    for cid, cnt in counts.items()
                    if cid in CROPS
                )
                await channel.send(
                    f"🔔 <@{uid}> 님의 농장 작물이 다 자랐습니다! ({summary}) — `손목걸고 농장`",
                    delete_after=AUTO_DELETE_SECONDS,
                )
            except Exception:
                logger.exception("수확 알람 전송 실패 (user_id=%s, channel_id=%s)", uid, ch_id)

    @check_harvest_alarms.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    @commands.command(name="농장")
    async def farm_cmd(self, ctx: commands.Context) -> None:
        profile, plots, inv, breeds, logs = await asyncio.to_thread(_load_farm_state_sync, ctx.author.id)
        embed = _build_farm_embed(ctx.author.display_name, profile, plots, inv, breeds, logs)
        await ctx.send(embed=embed, view=FarmMainView(ctx.author.id), delete_after=AUTO_DELETE_SECONDS)

    @commands.command(name="농사상점")
    async def farm_shop_cmd(self, ctx: commands.Context) -> None:
        profile, inv, listings, logs = await asyncio.to_thread(_load_shop_state_sync, ctx.author.id)
        embed = _build_farm_shop_embed(ctx.author.display_name, profile, listings, "\n".join(logs))
        await ctx.send(
            embed=embed,
            view=FarmShopView(ctx.author.id, profile, inv),
            delete_after=AUTO_DELETE_SECONDS,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FarmCog(bot))
