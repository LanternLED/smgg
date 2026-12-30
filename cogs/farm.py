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
    BREED_MAX_STAT,
    CROP_ORDER,
    CROPS,
    FARM_UPGRADES,
    FERTILIZER_CROP_COST,
    MAX_PLOTS,
    NOTIFICATION_LOG_LIMIT,
    auction_bundle_capacity,
    auction_slot_capacity,
    format_duration,
    greenhouse_yield_bonus,
    land_expand_cost,
    weather_match_bonus,
)
from farm_engine import (
    attempt_breed_upgrade,
    calc_auction_instant_chip_cost,
    calc_auction_unsold_rate,
    calc_breed_success_rate,
    calc_breed_upgrade_cost,
    calc_chip_speedup_cost,
    calc_effective_grow_seconds,
    calc_fallow_bonus,
    calc_hardy_grace_seconds,
    calc_plot_spoil_stage,
    compute_harvest,
    get_daily_weather,
    grade_from_stat,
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
    upgrades = profile["upgrades"]
    gh_lv = int(upgrades.get("greenhouse", 0))
    auto_lv = int(upgrades.get("auto_harvester", 0))
    weather_lv = int(upgrades.get("weather_expert", 0))
    h_alarm = bool(profile.get("alarm_enabled"))
    s_alarm = bool(profile.get("sale_alarm_enabled"))
    if h_alarm and s_alarm:
        alarm_str = "🔔 수확·판매"
    elif h_alarm:
        alarm_str = "🔔 수확"
    elif s_alarm:
        alarm_str = "🔔 판매"
    else:
        alarm_str = "🔕 OFF"

    w_bonus_pct = weather_match_bonus(weather_lv) * 100.0
    gh_bonus_pct = greenhouse_yield_bonus(gh_lv) * 100.0
    if auto_lv <= 0:
        auto_str = "미보유"
    elif profile.get("auto_harvest_enabled", 1):
        auto_str = f"🟢 ON (Lv.{auto_lv} · 3P고정)"
    else:
        auto_str = f"⚪ OFF (Lv.{auto_lv})"

    if gh_lv <= 0:
        gh_str = "미보유"
    elif profile.get("greenhouse_enabled", 0):
        gh_str = f"🟢 ON (+{gh_bonus_pct:g}%)"
    else:
        gh_str = f"⚪ OFF (+{gh_bonus_pct:g}%)"

    embed = discord.Embed(title=f"🌾 {user_name}님의 농장", color=discord.Color.green())
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 🧪 **비료:** `{profile['fertilizer']}개` · **알람:** `{alarm_str}`\n"
        f"{weather.emoji} **오늘 날씨:** `{weather.name}` ({weather.category_label} 작물 심기 수확량 `+{w_bonus_pct:g}%`)\n"
        f"🤖 **자동수확:** `{auto_str}` · 🏡 **비닐하우스:** `{gh_str}`"
    )

    empty_count = 0
    max_fallow_pct = 0
    crop_groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "fresh": 0,
            "wilted": 0,
            "fert": 0,
            "growing": 0,
            "weather_buff": 0,
            "gh_buff": 0,
            "min_ready_at": float("inf"),
        }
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
        c_mode = str(p.get("climate_mode") or "none")
        if c_mode == "weather":
            grp["weather_buff"] += 1
        elif c_mode == "greenhouse":
            grp["gh_buff"] += 1
        if ready_at > now:
            grp["growing"] += 1
            grp["min_ready_at"] = min(grp["min_ready_at"], ready_at)
        else:
            breed = breeds.get(cid_s, {})
            hardy = int(breed.get("hardy", 0))
            grow_sec = calc_effective_grow_seconds(cid_s, upgrades, breed_stats=breed)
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
        if grp["weather_buff"]:
            parts.append(f"✨날씨 {grp['weather_buff']}")
        if grp["gh_buff"]:
            parts.append(f"🏡하우스 {grp['gh_buff']}")
        lines.append(f"{crop.emoji} **{crop.name}** `{total}칸` — {' · '.join(parts)}")

    embed.add_field(
        name=f"🌱 밭 현황 ({len(plots)}/{MAX_PLOTS}칸)",
        value="\n".join(lines)[:1020] or "밭 정보가 없습니다.",
        inline=False,
    )

    if crops_inv:
        locked_set = set(profile.get("locked_crops", []))
        lot_lines = []
        for lot in crops_inv[:10]:
            cid = str(lot["crop_id"])
            if cid not in CROPS:
                continue
            f_icon = "✨" if lot["freshness"] == "fresh" else "🥀"
            lock_icon = "🔒" if cid in locked_set else ""
            d_short = str(lot["harvest_date"])[5:]  # MM-DD
            lot_lines.append(
                f"{lock_icon}{CROPS[cid].emoji}{CROPS[cid].name}×{lot['qty']} "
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
        today_weather = get_daily_weather(date.today())
        options: list[discord.SelectOption] = []
        for cid in CROP_ORDER:
            crop = CROPS[cid]
            if crop.category != category:
                continue
            seed_txt = "씨앗 무료" if crop.seed_cost <= 0 else f"씨앗 {crop.seed_cost}G"
            w_tag = f" · {today_weather.emoji}날씨보너스" if crop.category == today_weather.bonus_category else ""
            options.append(
                discord.SelectOption(
                    label=f"{crop.name} ({format_duration(crop.grow_seconds)})",
                    value=cid,
                    emoji=crop.emoji,
                    description=f"{seed_txt} · 기본 {crop.base_yield}개 (개당 {crop.base_price}G){w_tag}",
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


# ── 종자 개량 (0/0/0/0 → 100/100/100/100 종자 포인트 강화) ─────────
def _load_all_breeds_sync(user_id: int) -> dict[str, dict[str, int]]:
    with farm_db.get_farm_conn() as conn:
        return {cid: farm_db.get_breed_stats(conn, str(user_id), cid) for cid in CROP_ORDER}


class BreedCropSelect(discord.ui.Select):
    def __init__(
        self,
        user_id: int,
        selected_crop_id: str,
        breeds: dict[str, dict[str, int]],
        multi_attempts: int = 1,
    ) -> None:
        self.user_id = user_id
        self.multi_attempts = multi_attempts
        options: list[discord.SelectOption] = []
        for cid in CROP_ORDER[:25]:
            st = breeds.get(cid, {})
            sp = int(st.get("seed_points", 0))
            t = int(st.get("taste", 0))
            h = int(st.get("hardy", 0))
            y = int(st.get("yield_stat", 0))
            s = int(st.get("speed_stat", 0))
            options.append(
                discord.SelectOption(
                    label=f"{CROPS[cid].name} ({sp:,}P)",
                    value=cid,
                    emoji=CROPS[cid].emoji,
                    description=f"맛{t} · 강{h} · 양{y} · 속{s}",
                    default=(cid == selected_crop_id),
                )
            )
        super().__init__(placeholder="개량할 작물 선택", options=options, min_values=1, max_values=1, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        breeds = await asyncio.to_thread(_load_all_breeds_sync, self.user_id)
        view = BreedActionView(self.user_id, self.values[0], breeds, self.multi_attempts)
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)


class BreedActionView(discord.ui.View):
    def __init__(
        self,
        user_id: int,
        crop_id: str,
        breeds: dict[str, dict[str, int]],
        multi_attempts: int = 1,
    ) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        self.crop_id = crop_id
        self.multi_attempts = 10 if multi_attempts == 10 else 1
        self.add_item(BreedCropSelect(user_id, crop_id, breeds, self.multi_attempts))
        self.toggle_multi_btn.label = (
            "🔄 모드: 최대 10회" if self.multi_attempts == 10 else "🔄 모드: 1회 시도"
        )

    def build_embed(self, note: str = "") -> discord.Embed:
        with farm_db.get_farm_conn() as conn:
            profile = farm_db.ensure_profile(conn, str(self.user_id))
            stats = farm_db.get_breed_stats(conn, str(self.user_id), self.crop_id)
        crop = CROPS[self.crop_id]
        boost_lv = int(profile["upgrades"].get("breed_boost", 0))
        fail_red_pct = boost_lv * 0.5
        eff_grow = calc_effective_grow_seconds(self.crop_id, profile["upgrades"], breed_stats=stats)
        eff_grace = calc_hardy_grace_seconds(eff_grow, stats["hardy"])

        def _fmt_stat(key: str, icon: str, label: str, effect_txt: str) -> str:
            v = int(stats[key])
            if v >= BREED_MAX_STAT:
                next_txt = "✨ **MAX**"
            else:
                cost = calc_breed_upgrade_cost(v)
                rate_pct = calc_breed_success_rate(v, boost_lv) * 100.0
                next_txt = f"필요 `{cost}P` · 성공 `{rate_pct:.1f}%`"
            return f"{icon} **{label}** `{v}/{BREED_MAX_STAT}` ({grade_from_stat(v)}급) — {next_txt}\n  └ {effect_txt}"

        grace_mult = 2.0 + 3.0 * (stats["hardy"] / 100.0)
        unsold_pct = int(round(calc_auction_unsold_rate(stats["hardy"]) * 100))
        speed_red_pct = stats["speed_stat"] * 0.5
        taste_cook_pct = int(round((stats["taste"] / 100.0) * 40))
        taste_auto_pct = int(round((stats["taste"] / 100.0) * 35))
        yield_pct = stats["yield_stat"]

        embed = discord.Embed(
            title=f"🧬 종자 개량 연구 — {crop.emoji} {crop.name}",
            color=discord.Color.purple(),
        )
        embed.description = (
            f"🌱 **보유 {crop.name} 종자 포인트:** `{stats['seed_points']:,}P` · 누적 연구: `{stats['attempt_count']:,}회`\n"
            f"🎯 **종자 개량 숙련:** `Lv.{boost_lv}/100` (실패확률 `-{fail_red_pct:.1f}%` · 농사상점에서 강화)\n"
            f"⏱️ **예상 성장:** `{format_duration(eff_grow)}` · **1차 시듦 유예:** `{format_duration(eff_grace)}`\n\n"
            f"{_fmt_stat('taste', '🍽️', '맛', f'요리 가치 +{taste_cook_pct}% · 자동납품 +{taste_auto_pct}%')}\n"
            f"{_fmt_stat('hardy', '🛡️', '강인함', f'시듦 유예 {grace_mult:.2f}배 · 경매 유찰 보호 {unsold_pct}%')}\n"
            f"{_fmt_stat('yield_stat', '🌾', '양', f'수확량 +{yield_pct}%')}\n"
            f"{_fmt_stat('speed_stat', '⚡', '빠른 성장', f'성장시간 -{speed_red_pct:.1f}% (유예도 비례 감소 → 강인함으로 상쇄)')}\n\n"
            f"💡 강화 실패 시 수치 하락 없이 포인트만 소모됩니다. (1칸당 수동5 / 자동·자동ON 3 / 시듦2 / 비료1P)"
        )
        if note:
            embed.add_field(name="연구 결과", value=note, inline=False)
        return embed

    async def _run_upgrade(
        self,
        interaction: discord.Interaction,
        stat_key: str,
        stat_label: str,
    ) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return

        def _attempt() -> tuple[str, dict[str, dict[str, int]]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                boost_lv = int(profile["upgrades"].get("breed_boost", 0))
                cur = farm_db.get_breed_stats(conn, str(self.user_id), self.crop_id)
                start_val = int(cur[stat_key])

                if start_val >= BREED_MAX_STAT:
                    breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                    conn.commit()
                    return f"✨ **{stat_label}** 항목은 이미 만렙(`{BREED_MAX_STAT}`)입니다!", breeds

                first_cost = calc_breed_upgrade_cost(start_val)
                if cur["seed_points"] < first_cost:
                    breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                    conn.commit()
                    return (
                        f"종자 포인트가 부족합니다. (필요: `{first_cost}P`, 보유: `{cur['seed_points']:,}P`)",
                        breeds,
                    )

                tries = 0
                successes = 0
                spent = 0
                last_rate = 0.0
                for _ in range(self.multi_attempts):
                    val = int(cur[stat_key])
                    if val >= BREED_MAX_STAT:
                        break
                    cost = calc_breed_upgrade_cost(val)
                    if cur["seed_points"] < cost:
                        break
                    cur["seed_points"] -= cost
                    cur["attempt_count"] += 1
                    spent += cost
                    tries += 1
                    ok, new_val, rate = attempt_breed_upgrade(val, boost_lv)
                    last_rate = rate
                    cur[stat_key] = new_val
                    if ok:
                        successes += 1

                farm_db.save_breed_stats(
                    conn,
                    str(self.user_id),
                    self.crop_id,
                    cur,
                    cur["attempt_count"],
                    seed_points=cur["seed_points"],
                )
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()

                end_val = int(cur[stat_key])
                if tries == 1:
                    if successes == 1:
                        msg = (
                            f"🎉 **{stat_label} 개량 성공!** `{start_val} → {end_val}` "
                            f"(-{spent:,}P · 확률 {last_rate * 100:.1f}%)"
                        )
                    else:
                        msg = (
                            f"💨 **{stat_label} 개량 실패…** `{start_val}` 유지 "
                            f"(-{spent:,}P · 확률 {last_rate * 100:.1f}%)"
                        )
                else:
                    msg = (
                        f"🔬 **{stat_label} {tries}회 연속 개량:** 성공 `{successes}회` / 실패 `{tries - successes}회` "
                        f"(`{start_val} → {end_val}` · -{spent:,}P)"
                    )
                return msg, breeds

        note, breeds = await asyncio.to_thread(_attempt)
        new_view = BreedActionView(self.user_id, self.crop_id, breeds, self.multi_attempts)
        embed = await asyncio.to_thread(new_view.build_embed, note)
        await interaction.response.edit_message(embed=embed, view=new_view)

    @discord.ui.button(label="🍽️ 맛", style=discord.ButtonStyle.primary, row=1)
    async def upg_taste_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._run_upgrade(interaction, "taste", "맛")

    @discord.ui.button(label="🛡️ 강인함", style=discord.ButtonStyle.primary, row=1)
    async def upg_hardy_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._run_upgrade(interaction, "hardy", "강인함")

    @discord.ui.button(label="🌾 양", style=discord.ButtonStyle.primary, row=1)
    async def upg_yield_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._run_upgrade(interaction, "yield_stat", "양")

    @discord.ui.button(label="⚡ 빠른성장", style=discord.ButtonStyle.primary, row=1)
    async def upg_speed_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await self._run_upgrade(interaction, "speed_stat", "빠른 성장")

    @discord.ui.button(label="🔄 모드: 1회 시도", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_multi_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        nxt_mode = 10 if self.multi_attempts == 1 else 1
        breeds = await asyncio.to_thread(_load_all_breeds_sync, self.user_id)
        new_view = BreedActionView(self.user_id, self.crop_id, breeds, nxt_mode)
        embed = await asyncio.to_thread(new_view.build_embed)
        await interaction.response.edit_message(embed=embed, view=new_view)

    @discord.ui.button(label="농장으로", style=discord.ButtonStyle.danger, row=2)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 사용할 수 있습니다.", ephemeral=True)
            return
        profile, plots, inv, breeds, _ = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds)
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


# ── 알림 설정 & 최근 알림 로그 (최대 20건) ───────────────────────
class FarmAlarmView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id

    def build_embed(self, note: str = "") -> discord.Embed:
        with farm_db.get_farm_conn() as conn:
            profile = farm_db.ensure_profile(conn, str(self.user_id))
            notifs = farm_db.get_recent_notifications(conn, str(self.user_id), NOTIFICATION_LOG_LIMIT)

        h_str = "🔔 ON" if profile.get("alarm_enabled") else "🔕 OFF"
        s_str = "🔔 ON" if profile.get("sale_alarm_enabled") else "🔕 OFF"
        ch_id = profile.get("alarm_channel_id")
        ch_str = f"<#{ch_id}>" if ch_id else "미지정 (알림 ON 시 현재 채널 자동 지정)"

        embed = discord.Embed(title="🔔 농장 알림 설정 & 최근 로그", color=discord.Color.blurple())
        embed.description = (
            f"🌱 **수확 완료 알림:** `{h_str}` · 💰 **경매 판매·유찰 알림:** `{s_str}`\n"
            f"📍 **알림 채널:** {ch_str}\n"
            f"*(알림을 꺼두셔도 최근 {NOTIFICATION_LOG_LIMIT}건의 로그는 자동 기록됩니다)*"
        )

        if notifs:
            lines: list[str] = []
            total_len = 0
            for n in notifs:
                ts = int(float(n["created_at"]))
                line = f"• <t:{ts}:R> {n['message']}"
                if total_len + len(line) + 1 > 1000:
                    break
                lines.append(line)
                total_len += len(line) + 1
            log_text = "\n".join(lines)
        else:
            log_text = "아직 기록된 알림 로그가 없습니다."

        embed.add_field(
            name=f"📋 최근 알림 로그 (최대 {NOTIFICATION_LOG_LIMIT}건)",
            value=log_text,
            inline=False,
        )
        if note:
            embed.add_field(name="📢 안내", value=note, inline=False)
        return embed

    @discord.ui.button(label="🌱 수확 알림 ON/OFF", style=discord.ButtonStyle.primary, row=0)
    async def toggle_harvest_alarm_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 설정할 수 있습니다.", ephemeral=True)
            return
        ch_id = str(interaction.channel_id) if interaction.channel_id else None

        def _toggle() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                new_state = 0 if profile.get("alarm_enabled") else 1
                target_ch = ch_id if new_state else profile.get("alarm_channel_id")
                conn.execute(
                    "UPDATE farm_profile SET alarm_enabled = ?, alarm_channel_id = ? WHERE user_id = ?",
                    (new_state, target_ch, str(self.user_id)),
                )
                conn.commit()
                if new_state:
                    return "🔔 **수확 완료 알림 ON!** 작물이 다 자라면 현재 채널로 알려드립니다."
                return "🔕 **수확 완료 알림 OFF**로 전환했습니다. (로그는 계속 기록됩니다)"

        note = await asyncio.to_thread(_toggle)
        embed = await asyncio.to_thread(self.build_embed, note)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="💰 판매 알림 ON/OFF", style=discord.ButtonStyle.primary, row=0)
    async def toggle_sale_alarm_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 설정할 수 있습니다.", ephemeral=True)
            return
        ch_id = str(interaction.channel_id) if interaction.channel_id else None

        def _toggle() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                new_state = 0 if profile.get("sale_alarm_enabled") else 1
                target_ch = ch_id if new_state else profile.get("alarm_channel_id")
                conn.execute(
                    "UPDATE farm_profile SET sale_alarm_enabled = ?, alarm_channel_id = ? WHERE user_id = ?",
                    (new_state, target_ch, str(self.user_id)),
                )
                conn.commit()
                if new_state:
                    return "🔔 **경매 판매·유찰 알림 ON!** 출품한 작물이 팔리거나 정산되면 알려드립니다."
                return "🔕 **경매 판매·유찰 알림 OFF**로 전환했습니다. (로그는 계속 기록됩니다)"

        note = await asyncio.to_thread(_toggle)
        embed = await asyncio.to_thread(self.build_embed, note)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="📍 이 채널로 변경", style=discord.ButtonStyle.secondary, row=0)
    async def set_channel_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 설정할 수 있습니다.", ephemeral=True)
            return
        ch_id = str(interaction.channel_id) if interaction.channel_id else None

        def _set_ch() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                farm_db.ensure_profile(conn, str(self.user_id))
                conn.execute(
                    "UPDATE farm_profile SET alarm_channel_id = ? WHERE user_id = ?",
                    (ch_id, str(self.user_id)),
                )
                conn.commit()
                return "📍 알림 수신 채널을 현재 채널로 변경했습니다."

        note = await asyncio.to_thread(_set_ch)
        embed = await asyncio.to_thread(self.build_embed, note)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="농장으로", style=discord.ButtonStyle.danger, row=0)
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
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                auto_active = (
                    int(profile["upgrades"].get("auto_harvester", 0)) > 0
                    and bool(profile.get("auto_harvest_enabled", 1))
                )
                fresh_totals: dict[str, int] = defaultdict(int)
                wilted_totals: dict[str, int] = defaultdict(int)
                seed_pts_totals: dict[str, int] = defaultdict(int)
                fert_gained = 0

                for p in plots:
                    if p["crop_id"] is None or float(p["ready_at"]) > now:
                        continue
                    cid = str(p["crop_id"])
                    breed = farm_db.get_breed_stats(conn, str(self.user_id), cid)
                    grow_sec = calc_effective_grow_seconds(cid, profile["upgrades"], breed_stats=breed)
                    spoil = calc_plot_spoil_stage(grow_sec, float(p["ready_at"]), now, breed["hardy"])

                    outcome = compute_harvest(
                        cid,
                        breed_stats=breed,
                        upgrades=profile["upgrades"],
                        climate_mode=str(p.get("climate_mode") or "none"),
                        fertilized=bool(p["fertilized"]),
                        fallow_bonus=float(p["fallow_bonus"] or 0.0),
                        is_auto=False,
                        auto_harvest_active=auto_active,
                        spoil_stage=spoil,
                    )
                    fert_gained += outcome.fertilizer_gained
                    if outcome.seed_points_gained > 0:
                        seed_pts_totals[cid] += outcome.seed_points_gained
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
                            fallow_since = ?, fallow_bonus = 0.0, climate_mode = 'none',
                            fertilized = 0, alarm_sent = 0
                        WHERE user_id = ? AND slot_idx = ?
                        """,
                        (now, str(self.user_id), int(p["slot_idx"])),
                    )

                for cid, pts in seed_pts_totals.items():
                    farm_db.add_seed_points(conn, str(self.user_id), cid, pts)

                if fert_gained > 0:
                    conn.execute(
                        "UPDATE farm_profile SET fertilizer = fertilizer + ? WHERE user_id = ?",
                        (fert_gained, str(self.user_id)),
                    )

                if fresh_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in fresh_totals.items())
                    logs.append(f"✅ 신선 수확: {summary}")
                if wilted_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in wilted_totals.items())
                    logs.append(f"🥀 시든 작물 수확(1차 유예 초과): {summary}")
                if fert_gained > 0:
                    logs.append(f"🧪 과숙 작물(2차 유예 초과) → 만능 비료 +{fert_gained}개 회수!")
                if seed_pts_totals:
                    sp_summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name} +{p}P" for c, p in seed_pts_totals.items())
                    auto_note = " (자동수확 ON · 3P 고정)" if auto_active else ""
                    logs.append(f"🌱 종자 포인트 획득{auto_note}: {sp_summary}")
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

    @discord.ui.button(label="🧪 일괄 비료", style=discord.ButtonStyle.secondary, row=0)
    async def fertilize_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_fert() -> tuple[
            dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str]
        ]:
            today = date.today()
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                fertilized = 0
                fert_stock = int(profile["fertilizer"])

                for p in plots:
                    if p["crop_id"] is None or p["fertilized"] or fert_stock <= 0:
                        continue
                    fert_stock -= 1
                    conn.execute(
                        "UPDATE farm_plots SET fertilized = 1 WHERE user_id = ? AND slot_idx = ?",
                        (str(self.user_id), int(p["slot_idx"])),
                    )
                    fertilized += 1

                if fertilized > 0:
                    conn.execute(
                        "UPDATE farm_profile SET fertilizer = ? WHERE user_id = ?",
                        (fert_stock, str(self.user_id)),
                    )
                    logs.append(f"🧪 만능 비료 {fertilized}칸 살포! (수확량 +25%)")
                else:
                    logs.append("비료를 살포할 밭이 없거나 보유 비료가 없습니다.")
                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()
                return profile, plots, inv, breeds, logs

        profile, plots, inv, breeds, logs = await asyncio.to_thread(_do_fert)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🧬 종자 개량", style=discord.ButtonStyle.secondary, row=0)
    async def breed_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        breeds = await asyncio.to_thread(_load_all_breeds_sync, self.user_id)
        view = BreedActionView(self.user_id, CROP_ORDER[0], breeds)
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

    @discord.ui.button(label="🔔 알림·로그", style=discord.ButtonStyle.secondary, row=1)
    async def alarm_toggle_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        view = FarmAlarmView(self.user_id)
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="🤖 자동수확 ON/OFF", style=discord.ButtonStyle.secondary, row=1)
    async def auto_harvest_toggle_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _toggle_auto() -> tuple[bool, list[str]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, _, logs = farm_db.settle_user_farm(conn, str(self.user_id))
                if int(profile["upgrades"].get("auto_harvester", 0)) <= 0:
                    conn.commit()
                    return False, ["농사상점에서 먼저 **[자동 수확·재파종]**을 구매해 주세요."]
                new_state = 0 if profile.get("auto_harvest_enabled", 1) else 1
                conn.execute(
                    "UPDATE farm_profile SET auto_harvest_enabled = ? WHERE user_id = ?",
                    (new_state, str(self.user_id)),
                )
                conn.commit()
                if new_state:
                    logs.append("🤖 **자동 수확 ON!** 방치 시 자동 재파종되며, 수동 수확도 신선 3P로 고정됩니다.")
                else:
                    logs.append("✋ **자동 수확 OFF!** 수동 모드로 전환되어 신선 수확 시 5P를 획득합니다.")
                return True, logs

        ok, logs = await asyncio.to_thread(_toggle_auto)
        if not ok:
            await interaction.response.send_message(logs[0], ephemeral=True)
            return
        profile, plots, inv, breeds, _ = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(interaction.user.display_name, profile, plots, inv, breeds, logs)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🏡 비닐하우스 ON/OFF", style=discord.ButtonStyle.secondary, row=1)
    async def greenhouse_toggle_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _toggle_gh() -> tuple[bool, str]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                gh_lv = int(profile["upgrades"].get("greenhouse", 0))
                if gh_lv <= 0:
                    conn.commit()
                    return False, "농사상점에서 먼저 **[비닐하우스]**를 구매해 주세요."
                new_state = 0 if profile.get("greenhouse_enabled", 0) else 1
                conn.execute(
                    "UPDATE farm_profile SET greenhouse_enabled = ? WHERE user_id = ?",
                    (new_state, str(self.user_id)),
                )
                conn.commit()
                bonus_pct = greenhouse_yield_bonus(gh_lv) * 100.0
                if new_state:
                    return True, f"🏡 **비닐하우스 ON!** 앞으로 심는 작물은 날씨 대신 비닐하우스 `+{bonus_pct:g}%`가 적용됩니다."
                return True, "☀️ **비닐하우스 OFF!** 앞으로 심는 작물은 심는 시점의 오늘 날씨 보너스를 따릅니다."

        ok, msg = await asyncio.to_thread(_toggle_gh)
        if not ok:
            await interaction.response.send_message(msg, ephemeral=True)
            return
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
    slot_cap = auction_slot_capacity(int(profile["upgrades"].get("auction_slots", 0)))
    next_land_txt = f"{land_expand_cost(plots_n):,}G" if plots_n < MAX_PLOTS else "MAX"
    locked_ids = [cid for cid in profile.get("locked_crops", []) if cid in CROPS]
    lock_line = (
        f"\n🔒 **판매 잠금 작물:** {' · '.join(f'{CROPS[c].emoji}{CROPS[c].name}' for c in locked_ids)}"
        if locked_ids
        else ""
    )

    embed = discord.Embed(title=f"🏪 {user_name}님의 농사상점 & 경매장 출품", color=discord.Color.gold())
    embed.description = (
        f"🪙 **골드:** `{profile['gold']:,}G` · 🟫 **밭:** `{plots_n}/{MAX_PLOTS}칸` (다음: `{next_land_txt}`)\n"
        f"📦 **경매 묶음:** 최대 `{bundle_cap}개` · 🏛️ **동시 등록 슬롯:** `{len(listings)}/{slot_cap}건` "
        f"(24시간 등록 · 즉시 도매/유찰 시 강인함 50~100%){lock_line}"
    )

    manual_lines, auto_lines = [], []
    for uid_key, udef in FARM_UPGRADES.items():
        lv = int(profile["upgrades"].get(uid_key, 0))
        nxt = f"{udef.cost_for_next(lv):,}G" if lv < udef.max_level else "MAX"
        line = f"• **{udef.name}** `Lv.{lv}/{udef.max_level}` (다음: `{nxt}`)\n  └ {udef.summary}"
        if udef.tree == "manual":
            manual_lines.append(line)
        else:
            auto_lines.append(line)

    embed.add_field(name="✋ 수동 효율 트리", value="\n".join(manual_lines)[:1020], inline=False)
    embed.add_field(name="🤖 자동화 & 유통 트리", value="\n".join(auto_lines)[:1020], inline=False)

    if listings:
        a_lines = []
        for row in listings[:8]:
            cid = str(row["crop_id"])
            qty = int(row["qty"])
            exp_ts = int(row["expires_at"])
            rem = max(0.0, float(row["expires_at"]) - now)
            skip_chips = calc_auction_instant_chip_cost(rem)
            rate = calc_auction_unsold_rate(int(row["avg_hardy"]))
            inst_payout = max(1, int(round(CROPS[cid].base_price * qty * rate)))
            a_lines.append(
                f"• #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
                f"(개당 `{row['unit_price']}G` · 마감 <t:{exp_ts}:R> · 즉시 `{inst_payout:,}G` / `{skip_chips:,}칩`)"
            )
        if len(listings) > 8:
            a_lines.append(f"… 외 {len(listings) - 8}건")
        embed.add_field(name=f"🏛️ 내 경매장 출품 현황 ({len(listings)}/{slot_cap})", value="\n".join(a_lines)[:1020], inline=False)

    if note:
        embed.add_field(name="📢 안내", value=note[:1020], inline=False)
    embed.set_footer(text="창고 전량 즉시판매: 잠금 제외 강인함 50~100% · 출품 즉시정산: 60초=1칩 (10분 뒤 자동 삭제)")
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


class CropLockSelect(discord.ui.Select):
    def __init__(self, user_id: int, locked_crops: list[str]) -> None:
        self.user_id = user_id
        locked_set = set(locked_crops)
        options = [
            discord.SelectOption(
                label=CROPS[cid].name,
                value=cid,
                emoji=CROPS[cid].emoji,
                description="🔒 현재 판매 잠금 중" if cid in locked_set else "즉시 전량판매 대상",
                default=(cid in locked_set),
            )
            for cid in CROP_ORDER[:25]
        ]
        super().__init__(
            placeholder="판매 잠금할 작물을 모두 선택하세요 (0개 선택 시 전체 해제)",
            options=options,
            min_values=0,
            max_values=len(options),
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 설정할 수 있습니다.", ephemeral=True)
            return
        selected = list(self.values)

        def _save_locks() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                saved = farm_db.set_locked_crops(conn, str(self.user_id), selected)
                conn.commit()
                if not saved:
                    return "🔓 모든 작물의 판매 잠금을 해제했습니다."
                names = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}" for c in saved)
                return f"🔒 판매 잠금 저장 완료 (즉시 전량판매 제외): {names}"

        msg = await asyncio.to_thread(_save_locks)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))


class CropLockView(discord.ui.View):
    def __init__(self, user_id: int, locked_crops: list[str]) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        self.add_item(CropLockSelect(user_id, locked_crops))

    @discord.ui.button(label="농사상점으로", style=discord.ButtonStyle.danger, row=1)
    async def back_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))


class FarmShopView(discord.ui.View):
    def __init__(self, user_id: int, profile: dict[str, Any], crops_inv: list[dict[str, Any]]) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
        self.add_item(FarmShopUpgradeSelect(user_id, profile))
        self.add_item(AuctionCropSelect(user_id, crops_inv, bundle_cap))

    @discord.ui.button(label="💵 창고 전량 즉시판매", style=discord.ButtonStyle.primary, row=2)
    async def instant_sell_warehouse_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _sell_all() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                _, _, msg = farm_db.sell_all_crops_instant(conn, str(self.user_id))
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_sell_all)
        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))

    @discord.ui.button(label="🔒 작물 판매잠금", style=discord.ButtonStyle.secondary, row=2)
    async def lock_crops_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return
        profile, _, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name,
            profile,
            listings,
            "🔒 아래 드롭다운에서 **창고 전량 즉시판매에서 제외할 작물**을 선택하세요.",
        )
        await interaction.response.edit_message(
            embed=embed,
            view=CropLockView(self.user_id, list(profile.get("locked_crops", []))),
        )

    @discord.ui.button(label="⚡ 출품 즉시정산(60초=1칩)", style=discord.ButtonStyle.danger, row=2)
    async def instant_sell_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        now = time.time()

        def _oldest_listing() -> dict[str, Any] | None:
            with farm_db.get_farm_conn() as conn:
                row = conn.execute(
                    "SELECT * FROM auction_listings WHERE seller_id = ? "
                    "AND status = 'open' ORDER BY listing_id ASC LIMIT 1",
                    (str(self.user_id),),
                ).fetchone()
                return dict(row) if row else None

        listing = await asyncio.to_thread(_oldest_listing)
        if listing is None:
            await interaction.response.send_message("즉시 정산할 진행 중인 경매 매물이 없습니다.", ephemeral=True)
            return

        rem = max(0.0, float(listing["expires_at"]) - now)
        cost = calc_auction_instant_chip_cost(rem)
        if cost > 0:
            _, ok_chip = await utils.update_user(self.user_id, lambda st: _deduct_chips_strict(st, cost))
            if not ok_chip:
                await interaction.response.send_message(
                    f"칩이 부족합니다! (#{listing['listing_id']} 즉시 정산: `{cost:,}칩` 필요 · 60초당 1칩)",
                    ephemeral=True,
                )
                return

        def _settle_now() -> tuple[bool, str]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                ok_s, msg = farm_db.settle_auction_listing_instant(
                    conn, str(self.user_id), listing_id=int(listing["listing_id"])
                )
                conn.commit()
                return ok_s, msg

        ok_s, msg = await asyncio.to_thread(_settle_now)
        if not ok_s and cost > 0:
            # 직전에 이미 판매/만료된 경우 차감한 칩 자동 환불
            await utils.update_user(
                self.user_id,
                lambda st: st.__setitem__("chips", int(st.get("chips", 0)) + cost),
            )
        elif ok_s and cost > 0:
            msg += f" (-{cost:,}칩)"

        profile, inv, listings, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(interaction.user.display_name, profile, listings, msg)
        await interaction.response.edit_message(embed=embed, view=FarmShopView(self.user_id, profile, inv))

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
        """30초마다 로컬 SQLite만 경량 조회해 수확 완료·경매 판매/유찰 알림을 처리한다."""
        def _pop() -> tuple[
            list[tuple[str, str, dict[str, int]]],
            list[tuple[str, str, list[str]]],
        ]:
            now = time.time()
            conn = farm_db.get_farm_conn()
            try:
                # 처리할 작업이 없으면 쓰기 락 없이 즉시 종료
                if not farm_db.has_background_farm_work(conn, now):
                    return [], []
                conn.execute("BEGIN IMMEDIATE")
                harvest_due = farm_db.pop_due_harvest_alarms(conn, now)
                sale_due = farm_db.pop_due_sale_pushes(conn, now)
                conn.commit()
                return harvest_due, sale_due
            finally:
                conn.close()

        try:
            harvest_list, sale_list = await asyncio.to_thread(_pop)
        except Exception:
            logger.exception("농장 백그라운드 알림 조회 중 오류 발생")
            return

        async def _send_to_channel(ch_id: str, text: str, uid: str) -> None:
            try:
                channel = self.bot.get_channel(int(ch_id))
                if channel is None:
                    channel = await self.bot.fetch_channel(int(ch_id))
                if not isinstance(channel, discord.abc.Messageable):
                    return
                await channel.send(text, delete_after=AUTO_DELETE_SECONDS)
            except Exception:
                logger.exception("농장 알림 전송 실패 (user_id=%s, channel_id=%s)", uid, ch_id)

        for uid, ch_id, counts in harvest_list:
            summary = ", ".join(
                f"{CROPS[cid].emoji}{CROPS[cid].name} {cnt}칸"
                for cid, cnt in counts.items()
                if cid in CROPS
            )
            if summary:
                await _send_to_channel(
                    ch_id,
                    f"🔔 <@{uid}> 님의 농장 작물이 다 자랐습니다! ({summary}) — `손목걸고 농장`",
                    uid,
                )

        for uid, ch_id, messages in sale_list:
            body = "\n".join(messages[:5])
            if len(messages) > 5:
                body += f"\n… 외 {len(messages) - 5}건 (`손목걸고 농장` → 알림·로그)"
            await _send_to_channel(ch_id, f"🔔 <@{uid}> 님의 경매 알림!\n{body}", uid)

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
