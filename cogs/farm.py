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
    FARM_AUTO_DELETE_SECONDS,
    FARM_UPGRADES,
    FERTILIZER_CROP_COST,
    NOTIFICATION_LOG_LIMIT,
    NPC_AUTO_BUY_CHANCE,
    NPC_MANUAL_BUY_CHANCE,
    auction_bundle_capacity,
    auction_slot_capacity,
    format_duration,
    greenhouse_yield_bonus,
    land_expand_cost,
    max_plots_for_level,
    weather_match_bonus,
)
from farm_engine import (
    attempt_breed_upgrade,
    calc_auction_instant_chip_cost,
    calc_auction_instant_settle_chips,
    calc_auction_unsold_payout,
    calc_auction_unsold_rate,
    calc_breed_success_rate,
    calc_breed_upgrade_cost,
    calc_chip_speedup_cost,
    calc_crop_listing_unit_price,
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


_UPGRADE_SHORT_INFO: dict[str, tuple[str, str]] = {
    "short_mastery": ("단기 숙련", ""),
    "mid_mastery": ("중기 숙련", ""),
    "long_mastery": ("장기 숙련", ""),
    "breed_boost": ("개량 숙련", "실패 -0.5%"),
    "weather_expert": ("날씨 강화", "보너스 +0.8%"),
    "auto_harvester": ("자동 수확", "방치 재파종"),
    "greenhouse": ("비닐하우스", "전작물 +0.5%"),
    "auto_delivery": ("자동 납품", "보장가 +2%"),
    "bundle_size": ("경매 묶음", "묶음 +1개"),
    "auction_slots": ("경매 슬롯", "슬롯 +1건"),
}

_FRESHNESS_ICONS: dict[str, str] = {
    "fresh": "✨",
    "wilted": "🥀",
    "ruined": "🦠",
}


def _get_player_level_sync(user_id: int) -> int:
    try:
        scores = utils.load_scores(str(user_id))
        return max(0, int(scores.get("level", 0)))
    except Exception:
        logger.exception("플레이어 레벨 조회 실패 (user_id=%s)", user_id)
        return 0


def _add_feedback_field(
    embed: discord.Embed,
    messages: list[str] | str | None,
    title: str = "💬 실행 결과",
) -> None:
    """설명·상태 영역과 시각적으로 완전히 구분되는 피드백 블록을 추가한다."""
    if not messages:
        return
    if isinstance(messages, str):
        lines = [line.strip() for line in messages.splitlines() if line.strip()]
    else:
        lines = [line.strip() for line in messages if line and line.strip()]
    if not lines:
        return
    quoted = "\n".join(f"> {line}" for line in lines[-5:])
    value = f"**{title}**\n{quoted}"
    embed.add_field(name="━━━━━━━━━━━━━━", value=value[:1020], inline=False)


def _build_farm_embed(
    user_name: str,
    profile: dict[str, Any],
    plots: list[dict[str, Any]],
    crops_inv: list[dict[str, Any]],
    breeds: dict[str, dict[str, int]],
    logs: list[str] | None = None,
    *,
    player_level: int = 0,
) -> discord.Embed:
    now = time.time()
    today = date.today()
    weather = get_daily_weather(today)
    max_plots = max_plots_for_level(player_level)
    upgrades = profile["upgrades"]
    gh_lv = int(upgrades.get("greenhouse", 0))
    auto_lv = int(upgrades.get("auto_harvester", 0))
    weather_lv = int(upgrades.get("weather_expert", 0))
    h_alarm = bool(profile.get("alarm_enabled"))
    s_alarm = bool(profile.get("sale_alarm_enabled"))
    if h_alarm and s_alarm:
        alarm_str = "🔔 **수확·판매**"
    elif h_alarm:
        alarm_str = "🔔 **수확**"
    elif s_alarm:
        alarm_str = "🔔 **판매**"
    else:
        alarm_str = "🔕 **알람 OFF**"

    w_bonus_pct = weather_match_bonus(weather_lv) * 100.0
    gh_bonus_pct = greenhouse_yield_bonus(gh_lv) * 100.0
    if auto_lv <= 0:
        auto_str = "미보유"
    elif profile.get("auto_harvest_enabled", 1):
        auto_str = f"🟢 Lv.{auto_lv}"
    else:
        auto_str = f"⚪ OFF (Lv.{auto_lv})"

    if gh_lv <= 0:
        gh_str = "미보유"
    elif profile.get("greenhouse_enabled", 0):
        gh_str = f"🟢 +{gh_bonus_pct:g}%"
    else:
        gh_str = "⚪ OFF"

    embed = discord.Embed(title=f"🌾 {user_name}님의 농장", color=discord.Color.green())
    embed.description = (
        f"🪙 **{profile['gold']:,}G** · 🧪 **비료 {profile['fertilizer']}개** · {alarm_str}\n"
        f"{weather.emoji} **{weather.name}** *({weather.category_label} 심기 +{w_bonus_pct:g}%)*\n"
        f"🤖 자동 `{auto_str}` · 🏡 하우스 `{gh_str}`"
    )

    empty_count = 0
    max_fallow_pct = 0
    crop_groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "fresh": 0,
            "wilted": 0,
            "ruined": 0,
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
                grp["ruined"] += 1

    lines: list[str] = []
    if empty_count > 0:
        f_txt = f" *(휴작 +{max_fallow_pct}%)*" if max_fallow_pct > 0 else ""
        lines.append(f"🟫 **빈 밭** `{empty_count}칸`{f_txt}")

    for cid_s, grp in crop_groups.items():
        crop = CROPS[cid_s]
        total = grp["fresh"] + grp["wilted"] + grp["ruined"] + grp["growing"]
        buff_badges: list[str] = []
        if grp["weather_buff"]:
            buff_badges.append("✨" if grp["weather_buff"] == total else f"✨{grp['weather_buff']}")
        if grp["gh_buff"]:
            buff_badges.append("🏡" if grp["gh_buff"] == total else f"🏡{grp['gh_buff']}")
        buff_txt = f" {' '.join(buff_badges)}" if buff_badges else ""

        status_parts: list[str] = []
        if grp["fresh"]:
            status_parts.append("✅ 수확 가능" if grp["fresh"] == total else f"✅ 수확 {grp['fresh']}")
        if grp["wilted"]:
            status_parts.append("🥀 시듦" if grp["wilted"] == total else f"🥀 시듦 {grp['wilted']}")
        if grp["ruined"]:
            status_parts.append("🦠 망함" if grp["ruined"] == total else f"🦠 망함 {grp['ruined']}")
        if grp["growing"]:
            ts = int(grp["min_ready_at"])
            # 디스코드 네이티브 타임스탬프로 표시 → 메시지 갱신 없이 클라이언트에서 실시간 카운트다운
            status_parts.append(f"⏳ <t:{ts}:R>" if grp["growing"] == total else f"⏳ {grp['growing']} (<t:{ts}:R>)")

        if len(status_parts) == 1:
            lines.append(f"{crop.emoji} **{crop.name}** `{total}칸`{buff_txt} · {status_parts[0]}")
        else:
            lines.append(f"{crop.emoji} **{crop.name}** `{total}칸`{buff_txt}\n└ {' · '.join(status_parts)}")

    embed.add_field(
        name=f"🌱 밭 현황 ({len(plots)}/{max_plots}칸)",
        value="\n".join(lines)[:1020] or "밭 정보가 없습니다.",
        inline=False,
    )

    if crops_inv:
        locked_set = set(profile.get("locked_crops", []))
        total_qty = sum(int(lot["qty"]) for lot in crops_inv if str(lot["crop_id"]) in CROPS)
        lot_lines = []
        for lot in crops_inv[:6]:
            cid = str(lot["crop_id"])
            if cid not in CROPS:
                continue
            f_icon = _FRESHNESS_ICONS.get(str(lot["freshness"]), "✨")
            lock_icon = "🔒" if cid in locked_set else ""
            d_short = str(lot["harvest_date"])[5:].replace("-", "/")
            lot_lines.append(
                f"{lock_icon}{CROPS[cid].emoji} **{CROPS[cid].name}** `×{lot['qty']}` "
                f"· {f_icon} 맛{lot['taste']} 강{lot['hardy']} ({d_short})"
            )
        if len(crops_inv) > 6:
            lot_lines.append(f"*… 외 {len(crops_inv) - 6}개 로트*")
        inv_title = f"🧺 수확 창고 (총 {total_qty:,}개)"
        inv_text = "\n".join(lot_lines)
    else:
        inv_title = "🧺 수확 창고"
        inv_text = "보유한 작물이 없습니다."
    embed.add_field(name=inv_title, value=inv_text[:1000], inline=False)

    _add_feedback_field(embed, logs, title="💬 최근 결과")

    embed.set_footer(text="상점: 농사상점(농장상점) · 요리: 주방")
    return embed


def _load_farm_state_sync(
    user_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str], int]:
    player_level = _get_player_level_sync(user_id)
    with farm_db.get_farm_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        profile, plots, logs = farm_db.settle_user_farm(conn, str(user_id))
        inv = farm_db.get_inventory(conn, str(user_id), "crop")
        breeds = {cid: farm_db.get_breed_stats(conn, str(user_id), cid) for cid in CROP_ORDER}
        conn.commit()
        return profile, plots, inv, breeds, logs, player_level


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
            str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], int
        ]:
            player_level = _get_player_level_sync(self.user_id)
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
                return msg, profile, plots, inv, breeds, player_level

        msg, profile, plots, inv, breeds, player_level = await asyncio.to_thread(_do_plant)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, [msg], player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class PlantCategoryView(discord.ui.View):
    def __init__(self, user_id: int, category: str = "short", mode: str = "all") -> None:
        super().__init__(timeout=FARM_AUTO_DELETE_SECONDS)
        self.user_id = user_id
        self.category = category
        self.mode = mode
        self.add_item(PlantCropSelect(user_id, category, mode))
        self.mode_all_btn.style = (
            discord.ButtonStyle.success if mode == "all" else discord.ButtonStyle.secondary
        )
        self.mode_half_btn.style = (
            discord.ButtonStyle.success if mode == "half" else discord.ButtonStyle.secondary
        )
        self.mode_one_btn.style = (
            discord.ButtonStyle.success if mode == "one" else discord.ButtonStyle.secondary
        )
        self.short_btn.style = (
            discord.ButtonStyle.primary if category == "short" else discord.ButtonStyle.secondary
        )
        self.mid_btn.style = (
            discord.ButtonStyle.primary if category == "mid" else discord.ButtonStyle.secondary
        )
        self.long_btn.style = (
            discord.ButtonStyle.primary if category == "long" else discord.ButtonStyle.secondary
        )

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
        super().__init__(timeout=FARM_AUTO_DELETE_SECONDS)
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
                next_txt = f"`{cost}P` · `{rate_pct:.1f}%`"
            return f"{icon} **{label}** `{v}` ({grade_from_stat(v)}급) — {next_txt}\n└ {effect_txt}"

        grace_mult = 2.0 + 3.0 * (stats["hardy"] / 100.0)
        unsold_pct = int(round(calc_auction_unsold_rate(stats["hardy"]) * 100))
        speed_red_pct = stats["speed_stat"] * 0.5
        taste_cook_pct = int(round((stats["taste"] / 100.0) * 40))
        taste_auto_pct = int(round((stats["taste"] / 100.0) * 35))
        yield_pct = stats["yield_stat"]

        embed = discord.Embed(
            title=f"🧬 종자 개량 — {crop.emoji} {crop.name}",
            color=discord.Color.purple(),
        )
        embed.description = (
            f"🌱 **포인트** `{stats['seed_points']:,}P` · 누적 `{stats['attempt_count']:,}회`\n"
            f"🎯 **개량 숙련** `Lv.{boost_lv}/100` *(실패 -{fail_red_pct:.1f}%)*\n"
            f"⏱️ **성장** `{format_duration(eff_grow)}` · **유예** `{format_duration(eff_grace)}`"
        )
        stats_lines = [
            _fmt_stat("taste", "🍽️", "맛", f"요리 +{taste_cook_pct}% · 납품 +{taste_auto_pct}%"),
            _fmt_stat("hardy", "🛡️", "강인함", f"유예 {grace_mult:.2f}배 · 경매보호 {unsold_pct}%"),
            _fmt_stat("yield_stat", "🌾", "양", f"수확량 +{yield_pct}%"),
            _fmt_stat("speed_stat", "⚡", "빠른 성장", f"성장 -{speed_red_pct:.1f}% (유예 비례 감소)"),
        ]
        embed.add_field(name="📊 능력치", value="\n".join(stats_lines), inline=False)
        _add_feedback_field(embed, note, title="🔬 연구 결과")
        embed.set_footer(text="실패 시 하락 없음 · 수동 5P / 자동 3P / 시듦 2P / 망함 1P")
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
        profile, plots, inv, breeds, _, player_level = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


# ── 알림 설정 & 최근 알림 로그 (최대 20건) ───────────────────────
class FarmAlarmView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=FARM_AUTO_DELETE_SECONDS)
        self.user_id = user_id

    def build_embed(self, note: str = "") -> discord.Embed:
        with farm_db.get_farm_conn() as conn:
            profile = farm_db.ensure_profile(conn, str(self.user_id))
            notifs = farm_db.get_recent_notifications(conn, str(self.user_id), NOTIFICATION_LOG_LIMIT)

        h_str = "🔔 ON" if profile.get("alarm_enabled") else "🔕 OFF"
        s_str = "🔔 ON" if profile.get("sale_alarm_enabled") else "🔕 OFF"
        ch_id = profile.get("alarm_channel_id")
        ch_str = f"<#{ch_id}>" if ch_id else "미지정 (알림 ON 시 현재 채널 자동 지정)"

        embed = discord.Embed(title="🔔 농장 알림 & 로그", color=discord.Color.blurple())
        embed.description = (
            f"🌱 **수확 알림** `{h_str}` · 💰 **판매 알림** `{s_str}`\n"
            f"📍 **수신 채널** {ch_str}"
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
            name=f"📋 최근 로그 (최대 {NOTIFICATION_LOG_LIMIT}건)",
            value=log_text,
            inline=False,
        )
        _add_feedback_field(embed, note, title="💬 설정 변경")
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
        profile, plots, inv, breeds, _, player_level = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=FarmMainView(self.user_id))


class FarmMainView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        # 농장 메시지 유지 시간(24시간)과 동일한 timeout으로 설정해 '상호작용 실패' 방지
        super().__init__(timeout=FARM_AUTO_DELETE_SECONDS)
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
            dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str], int
        ]:
            now = time.time()
            today = date.today()
            player_level = _get_player_level_sync(self.user_id)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile, plots, logs = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                auto_active = (
                    int(profile["upgrades"].get("auto_harvester", 0)) > 0
                    and bool(profile.get("auto_harvest_enabled", 1))
                )
                fresh_totals: dict[str, int] = defaultdict(int)
                wilted_totals: dict[str, int] = defaultdict(int)
                ruined_totals: dict[str, int] = defaultdict(int)
                seed_pts_totals: dict[str, int] = defaultdict(int)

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
                            freshness=outcome.spoil_stage,
                            harvest_date=today.isoformat(),
                        )
                        if outcome.spoil_stage == "ruined":
                            ruined_totals[cid] += outcome.qty
                        elif outcome.spoil_stage == "wilted":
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

                if fresh_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in fresh_totals.items())
                    logs.append(f"✅ 신선 수확: {summary}")
                if wilted_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in wilted_totals.items())
                    logs.append(f"🥀 시든 작물 수확(1차 유예 초과 · 75%가): {summary}")
                if ruined_totals:
                    summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name}×{q}" for c, q in ruined_totals.items())
                    logs.append(f"🦠 망한 작물 수확(2차 유예 초과 · 50%가/비료 전용): {summary}")
                if seed_pts_totals:
                    sp_summary = ", ".join(f"{CROPS[c].emoji}{CROPS[c].name} +{p}P" for c, p in seed_pts_totals.items())
                    auto_note = " (자동수확 ON · 3P 고정)" if auto_active else ""
                    logs.append(f"🌱 종자 포인트 획득{auto_note}: {sp_summary}")
                if not fresh_totals and not wilted_totals and not ruined_totals:
                    logs.append("아직 수확할 수 있는 작물이 없습니다.")

                profile, plots, _ = farm_db.settle_user_farm(conn, str(self.user_id), now_ts=now, today=today)
                inv = farm_db.get_inventory(conn, str(self.user_id), "crop")
                breeds = {cid: farm_db.get_breed_stats(conn, str(self.user_id), cid) for cid in CROP_ORDER}
                conn.commit()
                return profile, plots, inv, breeds, logs, player_level

        profile, plots, inv, breeds, logs, player_level = await asyncio.to_thread(_do_harvest)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, logs, player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🧪 일괄 비료", style=discord.ButtonStyle.secondary, row=0)
    async def fertilize_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return

        def _do_fert() -> tuple[
            dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, int]], list[str], int
        ]:
            today = date.today()
            player_level = _get_player_level_sync(self.user_id)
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
                return profile, plots, inv, breeds, logs, player_level

        profile, plots, inv, breeds, logs, player_level = await asyncio.to_thread(_do_fert)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, logs, player_level=player_level
        )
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

    @discord.ui.button(label="⚡ 칩 가속", style=discord.ButtonStyle.danger, row=1)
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
        profile, plots, inv, breeds, _, player_level = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        log = f"⚡ {slot_idx}번 밭 {CROPS[cid].name} 즉시 성장 완료! (-{cost:,}칩)"
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, [log], player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔔 알림·로그", style=discord.ButtonStyle.secondary, row=1)
    async def alarm_toggle_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인의 농장만 조작할 수 있습니다.", ephemeral=True)
            return
        view = FarmAlarmView(self.user_id)
        embed = await asyncio.to_thread(view.build_embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="🤖 자동수확", style=discord.ButtonStyle.secondary, row=1)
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
        profile, plots, inv, breeds, _, player_level = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, logs, player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🏡 비닐하우스", style=discord.ButtonStyle.secondary, row=1)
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
        profile, plots, inv, breeds, _, player_level = await asyncio.to_thread(_load_farm_state_sync, self.user_id)
        embed = _build_farm_embed(
            interaction.user.display_name, profile, plots, inv, breeds, [msg], player_level=player_level
        )
        await interaction.response.edit_message(embed=embed, view=self)


# ── 농사상점 + 24시간 경매장 출품 · 자동 순차 판매 대기열 ─────────
def _load_shop_state_sync(
    user_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str], int]:
    player_level = _get_player_level_sync(user_id)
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
        queue = farm_db.get_auction_queue(conn, str(user_id))
        conn.commit()
        return profile, inv, listings, queue, logs, player_level


def _build_farm_shop_embed(
    user_name: str,
    profile: dict[str, Any],
    listings: list[dict[str, Any]],
    queue: list[dict[str, Any]] | None = None,
    note: str = "",
    *,
    player_level: int = 0,
) -> discord.Embed:
    now = time.time()
    q_list = queue or []
    plots_n = int(profile["plots_unlocked"])
    max_plots = max_plots_for_level(player_level)
    bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
    slot_cap = auction_slot_capacity(int(profile["upgrades"].get("auction_slots", 0)))
    next_land_txt = f"다음 {land_expand_cost(plots_n):,}G" if plots_n < max_plots else "MAX"
    queue_txt = f" · ⏳ **대기열** `{len(q_list)}건`" if q_list else ""
    locked_ids = [cid for cid in profile.get("locked_crops", []) if cid in CROPS]
    lock_line = (
        f"\n🔒 **판매잠금** {' · '.join(f'{CROPS[c].emoji}{CROPS[c].name}' for c in locked_ids)}"
        if locked_ids
        else ""
    )

    embed = discord.Embed(title=f"🏪 {user_name}님의 농사상점", color=discord.Color.gold())
    embed.description = (
        f"🪙 **{profile['gold']:,}G** · 🟫 **밭 {plots_n}/{max_plots}칸** *({next_land_txt})*\n"
        f"📦 **묶음** `최대 {bundle_cap}개` · 🏛️ **경매** `{len(listings)}/{slot_cap}건`{queue_txt}{lock_line}"
    )

    def _fmt_upg(uid_key: str) -> str:
        udef = FARM_UPGRADES[uid_key]
        lv = udef.effective_level(int(profile["upgrades"].get(uid_key, 0)))
        cost_txt = f"`{udef.cost_for_next(lv):,}G`" if lv < udef.max_level else "`MAX`"
        short_name, short_tag = _UPGRADE_SHORT_INFO.get(uid_key, (udef.name, ""))
        tag_txt = f" *({short_tag})*" if short_tag else ""
        return f"• **{short_name}** `Lv.{lv}/{udef.max_level}` — {cost_txt}{tag_txt}"

    manual_lines = [
        _fmt_upg("short_mastery"),
        _fmt_upg("mid_mastery"),
        _fmt_upg("long_mastery"),
        "  *↳ 숙련 공통: 수확량 +1% · 성장 -0.5%/Lv*",
        _fmt_upg("breed_boost"),
        _fmt_upg("weather_expert"),
    ]
    auto_lines = [
        _fmt_upg("auto_harvester"),
        _fmt_upg("greenhouse"),
        _fmt_upg("auto_delivery"),
        _fmt_upg("bundle_size"),
        _fmt_upg("auction_slots"),
    ]

    embed.add_field(name="✋ 수동 효율", value="\n".join(manual_lines)[:1020], inline=False)
    embed.add_field(name="🤖 자동화 · 유통", value="\n".join(auto_lines)[:1020], inline=False)

    if listings:
        a_lines = []
        for row in listings[:5]:
            cid = str(row["crop_id"])
            qty = int(row["qty"])
            exp_ts = int(row["expires_at"])
            rem = max(0.0, float(row["expires_at"]) - now)
            skip_chips = calc_auction_instant_chip_cost(rem)
            freshness = str(row.get("freshness") or "fresh")
            f_badge = f"{_FRESHNESS_ICONS[freshness]}" if freshness != "fresh" else ""
            q_badge = "🔄" if row.get("is_auto_queue") else "🏛️"
            inst_payout = calc_auction_unsold_payout(cid, qty, int(row["avg_hardy"]), freshness)
            a_lines.append(
                f"{q_badge}**#{row['listing_id']}** {f_badge}{CROPS[cid].emoji} {CROPS[cid].name} `×{qty}` "
                f"· `{int(row['unit_price']):,}G` (<t:{exp_ts}:R>)\n"
                f"└ 즉시정산 `{inst_payout:,}G` (`{skip_chips:,}칩`)"
            )
        if len(listings) > 5:
            a_lines.append(f"*… 외 {len(listings) - 5}건*")
        embed.add_field(
            name=f"🏛️ 내 경매 출품 ({len(listings)}/{slot_cap}건)",
            value="\n".join(a_lines)[:1020],
            inline=False,
        )

    if q_list:
        total_q_qty = sum(int(q["qty"]) for q in q_list)
        q_lines = []
        for q in q_list[:4]:
            cid = str(q["crop_id"])
            if cid not in CROPS:
                continue
            qty = int(q["qty"])
            freshness = str(q.get("freshness") or "fresh")
            f_badge = f"{_FRESHNESS_ICONS[freshness]}" if freshness != "fresh" else ""
            dur_txt = format_duration(int(q["duration_seconds"]))
            q_lines.append(
                f"• {f_badge}{CROPS[cid].emoji} {CROPS[cid].name} `×{qty}` "
                f"· `{int(q['unit_price']):,}G` *(소요 {dur_txt})*"
            )
        if len(q_list) > 4:
            q_lines.append(f"*… 외 {len(q_list) - 4}묶음 대기 중*")
        embed.add_field(
            name=f"⏳ 경매 대기열 ({len(q_list)}묶음 · 총 {total_q_qty:,}개)",
            value="\n".join(q_lines)[:1020],
            inline=False,
        )

    _add_feedback_field(embed, note, title="💬 실행 결과")
    embed.set_footer(text="자동판매: 묶음 분할·감가골드×1초 · 즉시정산: 60초=1칩")
    return embed


def _build_crop_lock_embed(user_name: str, locked_crops: list[str]) -> discord.Embed:
    valid_locked = [cid for cid in locked_crops if cid in CROPS]
    lock_txt = (
        " · ".join(f"{CROPS[c].emoji} {CROPS[c].name}" for c in valid_locked)
        if valid_locked
        else "현재 잠금된 작물이 없습니다."
    )
    embed = discord.Embed(title=f"🔒 {user_name}님의 작물 판매잠금", color=discord.Color.gold())
    embed.description = (
        "아래 드롭다운에서 **창고 전량 자동판매에서 제외할 작물**을 선택하세요.\n"
        "*(0개 선택 시 전체 잠금 해제)*"
    )
    embed.add_field(name="현재 잠금 중", value=lock_txt, inline=False)
    return embed


def _build_farm_shop_guide_embed() -> discord.Embed:
    embed = discord.Embed(title="ℹ️ 농사상점 · 경매장 상세 안내", color=discord.Color.blurple())
    manual_desc = [
        f"• **{u.name}**\n  └ {u.summary}"
        for u in FARM_UPGRADES.values()
        if u.tree == "manual"
    ]
    auto_desc = [
        f"• **{u.name}**\n  └ {u.summary}"
        for u in FARM_UPGRADES.values()
        if u.tree != "manual"
    ]
    embed.add_field(name="✋ 수동 효율 트리", value="\n".join(manual_desc)[:1020], inline=False)
    embed.add_field(name="🤖 자동화 · 유통 트리", value="\n".join(auto_desc)[:1020], inline=False)
    embed.add_field(
        name="🏛️ 경매 · 자동판매 · 비료 규칙",
        value=(
            "• **밭 확장 상한:** 기본 100칸 + 플레이어 레벨\n"
            "• **신선도 기준가:** ✨신선 100% / 🥀시듦 75% / 🦠망함 50% *(망한 작물은 요리 불가)*\n"
            "• **경매장 출품:** 24시간 등록, 유찰 시 강인함 보호율(50~100%) 정산\n"
            "• **전량 자동판매:** 잠금 제외 작물을 묶음 단위로 대기열 등록 → 빈 슬롯에 자동 출품 "
            "(기준가로 유저 구매 가능, 미판매 시 감가 정산 골드×1초 · 최대 24시간 후 정산)\n"
            f"• **📚 고전 명작 NPC 매입:** 자동판매 **{int(round(NPC_AUTO_BUY_CHANCE * 100))}%** / "
            f"수동판매 **{int(round(NPC_MANUAL_BUY_CHANCE * 100))}%** 확률로 동서양 고전 주인공이 "
            "만료 전 랜덤 시점에 방문해 ✨신선·🥀시든 작물을 기준가로 매입 *(🦠망한 작물 제외)*\n"
            "• **출품 즉시정산:** 남은 시간 60초당 1칩으로 즉시 정산 "
            "*(NPC 방문 예정 매물은 방문 시점까지만 칩 차감 → 칩 절약 + 즉시 정가 매입)*\n"
            f"• **비료 제작:** 🦠망한 작물 동일 {FERTILIZER_CROP_COST}개 → 만능 비료 1개"
        ),
        inline=False,
    )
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
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )


class AuctionCropSelect(discord.ui.Select):
    def __init__(self, user_id: int, crops_inv: list[dict[str, Any]], bundle_cap: int) -> None:
        self.user_id = user_id
        self.bundle_cap = bundle_cap
        self.lot_map = {
            str(lot["lot_id"]): lot for lot in crops_inv if str(lot["crop_id"]) in CROPS
        }
        fresh_labels = {"fresh": "신선", "wilted": "시듦", "ruined": "망함"}
        options: list[discord.SelectOption] = []
        for lid, lot in list(self.lot_map.items())[:25]:
            cid = str(lot["crop_id"])
            qty = int(lot["qty"])
            freshness = str(lot["freshness"] or "fresh")
            f_str = fresh_labels.get(freshness, "신선")
            d_short = str(lot["harvest_date"])[5:]
            ref_price = calc_crop_listing_unit_price(cid, freshness)
            options.append(
                discord.SelectOption(
                    label=f"{CROPS[cid].name}×{qty} ({f_str}·맛{lot['taste']}·강{lot['hardy']})",
                    value=lid,
                    emoji=CROPS[cid].emoji,
                    description=f"수확 {d_short} · 최대 {min(qty, bundle_cap)}개 묶음 · 기준가 {ref_price}G",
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
        freshness = str(lot["freshness"] or "fresh")
        max_q = min(int(lot["qty"]), self.bundle_cap)
        ref_price = calc_crop_listing_unit_price(cid, freshness)
        modal = AuctionListModal(self.user_id, cid, max_q, ref_price, lot_id=int(lid))
        await interaction.response.send_modal(modal)


class FarmShopUpgradeSelect(discord.ui.Select):
    def __init__(self, user_id: int, profile: dict[str, Any], *, player_level: int = 0) -> None:
        self.user_id = user_id
        options: list[discord.SelectOption] = []

        plots_n = int(profile["plots_unlocked"])
        max_plots = max_plots_for_level(player_level)
        if plots_n < max_plots:
            cost = land_expand_cost(plots_n)
            options.append(
                discord.SelectOption(
                    label=f"밭 확장 ({plots_n + 1}칸 해금)",
                    value="land_expand",
                    emoji="🟫",
                    description=f"비용: {cost:,}G (최대 {max_plots}칸)",
                )
            )

        for uid_key, udef in FARM_UPGRADES.items():
            lv = udef.effective_level(int(profile["upgrades"].get(uid_key, 0)))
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
            player_level = _get_player_level_sync(self.user_id)
            max_plots = max_plots_for_level(player_level)
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                profile = farm_db.ensure_profile(conn, str(self.user_id))
                gold = int(profile["gold"])
                if choice == "land_expand":
                    cur = int(profile["plots_unlocked"])
                    if cur >= max_plots:
                        conn.commit()
                        return f"이미 현재 최대 밭 크기({max_plots}칸)입니다. (레벨업 시 상한 증가)"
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
                lv = udef.effective_level(int(upgrades.get(upg_id, 0)))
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
                promoted = 0
                if upg_id == "auction_slots":
                    promoted = farm_db.promote_auction_queue(conn, str(self.user_id))
                conn.commit()
                promo_txt = f" · 대기열 {promoted}건 자동 출품" if promoted > 0 else ""
                return f"✅ **{udef.name} Lv.{lv + 1}** 구매 완료! (-{cost:,}G{promo_txt})"

        msg = await asyncio.to_thread(_buy)
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )


class CropLockSelect(discord.ui.Select):
    def __init__(self, user_id: int, locked_crops: list[str]) -> None:
        self.user_id = user_id
        locked_set = set(locked_crops)
        options = [
            discord.SelectOption(
                label=CROPS[cid].name,
                value=cid,
                emoji=CROPS[cid].emoji,
                description="🔒 현재 판매 잠금 중" if cid in locked_set else "전량 자동판매 대상",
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
                return f"🔒 판매 잠금 저장 완료 (전량 자동판매 제외): {names}"

        msg = await asyncio.to_thread(_save_locks)
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )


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
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )


class FarmShopView(discord.ui.View):
    def __init__(
        self,
        user_id: int,
        profile: dict[str, Any],
        crops_inv: list[dict[str, Any]],
        queue: list[dict[str, Any]] | None = None,
        *,
        player_level: int = 0,
    ) -> None:
        super().__init__(timeout=AUTO_DELETE_SECONDS)
        self.user_id = user_id
        bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
        self.add_item(FarmShopUpgradeSelect(user_id, profile, player_level=player_level))
        self.add_item(AuctionCropSelect(user_id, crops_inv, bundle_cap))
        self.cancel_queue_btn.disabled = not bool(queue)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    @discord.ui.button(label="📦 전량 자동판매", style=discord.ButtonStyle.primary, row=2)
    async def auto_sell_warehouse_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _enqueue_all() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                _, _, _, msg = farm_db.enqueue_warehouse_auto_sale(conn, str(self.user_id))
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_enqueue_all)
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )

    @discord.ui.button(label="🔒 작물 판매잠금", style=discord.ButtonStyle.secondary, row=2)
    async def lock_crops_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return
        profile, _, _, _, _, _ = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        locked_crops = list(profile.get("locked_crops", []))
        embed = _build_crop_lock_embed(interaction.user.display_name, locked_crops)
        await interaction.response.edit_message(
            embed=embed,
            view=CropLockView(self.user_id, locked_crops),
        )

    @discord.ui.button(label="⚡ 출품 즉시정산", style=discord.ButtonStyle.danger, row=2)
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

        npc_buy_at = listing.get("npc_buy_at")
        cost, saved_chips = calc_auction_instant_settle_chips(
            float(listing["expires_at"]),
            now,
            npc_buy_at=float(npc_buy_at) if npc_buy_at is not None else None,
        )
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
        elif ok_s:
            if cost > 0 and saved_chips > 0:
                msg += f" (-{cost:,}칩 · NPC 방문으로 {saved_chips:,}칩 절약)"
            elif cost == 0 and saved_chips > 0:
                msg += f" (0칩 · NPC 이미 도착 · {saved_chips:,}칩 절약)"
            elif cost > 0:
                msg += f" (-{cost:,}칩)"

        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )

    @discord.ui.button(label="🧪 비료 제작(3개)", style=discord.ButtonStyle.success, row=2)
    async def craft_fert_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _craft() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                _, msg = farm_db.craft_fertilizer_from_ruined(conn, str(self.user_id))
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_craft)
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )

    @discord.ui.button(label="ℹ️ 상세 설명", style=discord.ButtonStyle.secondary, row=2)
    async def shop_guide_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=_build_farm_shop_guide_embed(), ephemeral=True)

    @discord.ui.button(label="↩️ 대기열 취소", style=discord.ButtonStyle.secondary, row=3)
    async def cancel_queue_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("본인만 이용할 수 있습니다.", ephemeral=True)
            return

        def _cancel() -> str:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                _, _, msg = farm_db.cancel_auction_queue(conn, str(self.user_id))
                conn.commit()
                return msg

        msg = await asyncio.to_thread(_cancel)
        profile, inv, listings, queue, _, player_level = await asyncio.to_thread(_load_shop_state_sync, self.user_id)
        embed = _build_farm_shop_embed(
            interaction.user.display_name, profile, listings, queue, msg, player_level=player_level
        )
        await interaction.response.edit_message(
            embed=embed, view=FarmShopView(self.user_id, profile, inv, queue, player_level=player_level)
        )


class FarmCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._loaded_at = time.time()
        farm_db.init_farm_db()

    async def cog_load(self) -> None:
        if not self.check_harvest_alarms.is_running():
            self.check_harvest_alarms.start()

    async def cog_unload(self) -> None:
        self.check_harvest_alarms.cancel()

    async def _delete_message_silent(self, ch_id: str, msg_id: str) -> None:
        try:
            channel = self.bot.get_channel(int(ch_id))
            if channel is None:
                channel = await self.bot.fetch_channel(int(ch_id))
            if not isinstance(channel, discord.abc.Messageable):
                return
            if hasattr(channel, "get_partial_message"):
                await channel.get_partial_message(int(msg_id)).delete()
            else:
                msg = await channel.fetch_message(int(msg_id))
                await msg.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        except Exception:
            logger.exception("농장 메시지 정리 실패 (channel_id=%s, message_id=%s)", ch_id, msg_id)

    @tasks.loop(seconds=30)
    async def check_harvest_alarms(self) -> None:
        """30초마다 로컬 SQLite만 경량 조회해 수확 완료·경매 판매/유찰 알림·만료 농장 메시지를 처리한다."""
        def _pop() -> tuple[
            list[tuple[str, str, dict[str, int]]],
            list[tuple[str, str, list[str]]],
            list[tuple[str, str]],
        ]:
            now = time.time()
            conn = farm_db.get_farm_conn()
            try:
                # 처리할 작업이 없으면 쓰기 락 없이 즉시 종료
                if not farm_db.has_background_farm_work(conn, now):
                    return [], [], []
                conn.execute("BEGIN IMMEDIATE")
                harvest_due = farm_db.pop_due_harvest_alarms(conn, now)
                sale_due = farm_db.pop_due_sale_pushes(conn, now)
                expired_panels = farm_db.pop_expired_farm_panel_messages(conn, now)
                conn.commit()
                return harvest_due, sale_due, expired_panels
            finally:
                conn.close()

        try:
            harvest_list, sale_list, expired_panels = await asyncio.to_thread(_pop)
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

        for ch_id, msg_id in expired_panels:
            await self._delete_message_silent(ch_id, msg_id)

    @check_harvest_alarms.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

        def _pop_stale() -> list[tuple[str, str]]:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                stale = farm_db.pop_farm_panel_messages_before(conn, self._loaded_at)
                conn.commit()
                return stale

        try:
            stale_panels = await asyncio.to_thread(_pop_stale)
        except Exception:
            logger.exception("재시작 후 기존 농장 메시지 목록 조회 실패")
            return

        for ch_id, msg_id in stale_panels:
            await self._delete_message_silent(ch_id, msg_id)

    @commands.command(name="농장", aliases=["농사"])
    async def farm_cmd(self, ctx: commands.Context) -> None:
        profile, plots, inv, breeds, logs, player_level = await asyncio.to_thread(_load_farm_state_sync, ctx.author.id)
        embed = _build_farm_embed(
            ctx.author.display_name, profile, plots, inv, breeds, logs, player_level=player_level
        )
        sent = await ctx.send(embed=embed, view=FarmMainView(ctx.author.id))
        now = time.time()

        def _track_panel() -> tuple[str, str] | None:
            with farm_db.get_farm_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                prev = farm_db.replace_farm_panel_message(
                    conn,
                    str(ctx.author.id),
                    str(sent.channel.id),
                    str(sent.id),
                    now,
                    now + FARM_AUTO_DELETE_SECONDS,
                )
                conn.commit()
                return prev

        prev_ref = await asyncio.to_thread(_track_panel)
        if prev_ref is not None:
            await self._delete_message_silent(prev_ref[0], prev_ref[1])

    @commands.command(name="농사상점", aliases=["농장상점"])
    async def farm_shop_cmd(self, ctx: commands.Context) -> None:
        profile, inv, listings, queue, logs, player_level = await asyncio.to_thread(
            _load_shop_state_sync, ctx.author.id
        )
        embed = _build_farm_shop_embed(
            ctx.author.display_name, profile, listings, queue, "\n".join(logs), player_level=player_level
        )
        await ctx.send(
            embed=embed,
            view=FarmShopView(ctx.author.id, profile, inv, queue, player_level=player_level),
            delete_after=AUTO_DELETE_SECONDS,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FarmCog(bot))
