"""관리자 발급 리딤 코드 시스템 디스코드 Cog.

별도의 DB 파일을 만들지 않고 기존 `scores.db`에 `redeem_codes`, `redeem_claims`
테이블을 추가해 관리한다.

명령어:
- 플레이어: `손목걸고 리딤 [코드]` (별칭: `리딤코드`, `쿠폰`, `redeem`)
- 관리자:
  - `손목걸고 리딤관리` (별칭: `리딤목록`): 나만 보기(Ephemeral) 관리 패널 (목록·생성 모달·삭제·정리)
  - `손목걸고 리딤생성 <코드> <재화> <수량> [유효시간] [개수]` (별칭: `쿠폰생성`)
  - `손목걸고 리딤삭제 <코드>` (별칭: `쿠폰삭제`)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import sqlite3
import time
from typing import Any

import discord
from discord.ext import commands

import farm_db
import utils

logger = logging.getLogger(__name__)

LAUNCHER_TIMEOUT_SECONDS = 30
ADMIN_VIEW_TIMEOUT_SECONDS = 300
PLAYER_LAUNCHER_TIMEOUT_SECONDS = 60
PUBLIC_RESULT_DELETE_SECONDS = 120
PUBLIC_ERROR_DELETE_SECONDS = 30


@dataclass(frozen=True)
class CurrencySpec:
    key: str
    name: str
    emoji: str
    unit: str
    store: str  # "scores" | "farm"
    aliases: tuple[str, ...]

    def format_amount(self, amount: int) -> str:
        if self.unit:
            return f"{amount:,}{self.unit}"
        return f"{amount:,}"


CURRENCIES: tuple[CurrencySpec, ...] = (
    CurrencySpec("score", "점수", "⏱️", "시간", "scores", ("점수", "시간", "score")),
    CurrencySpec("chips", "칩", "🎰", "칩", "scores", ("칩", "chip", "chips")),
    CurrencySpec("booster", "부스터", "🚀", "", "scores", ("부스터", "부스트", "booster")),
    CurrencySpec(
        "slot_ticket",
        "미니슬롯 티켓",
        "🎟️",
        "장",
        "scores",
        ("티켓", "슬롯티켓", "미니슬롯티켓", "ticket", "slot_ticket"),
    ),
    CurrencySpec("gold", "골드", "🪙", "G", "farm", ("골드", "g", "gold")),
    CurrencySpec("fertilizer", "만능 비료", "🧪", "개", "farm", ("비료", "만능비료", "fertilizer")),
)

CURRENCY_BY_KEY: dict[str, CurrencySpec] = {c.key: c for c in CURRENCIES}
CURRENCY_BY_ALIAS: dict[str, CurrencySpec] = {
    alias.lower(): spec
    for spec in CURRENCIES
    for alias in (spec.key, spec.name, *spec.aliases)
}

_UNLIMITED_TOKENS = {"", "무제한", "없음", "무한", "none", "null", "unlimited", "inf", "-", "0"}
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*(일|시간|분|초|d|h|m|s)", re.IGNORECASE)
_COUNT_TOKEN_RE = re.compile(r"^(\d+)\s*(?:개|명|회)?$")
_UNIT_SECONDS = {
    "일": 86400,
    "d": 86400,
    "시간": 3600,
    "h": 3600,
    "분": 60,
    "m": 60,
    "초": 1,
    "s": 1,
}


def is_admin(user_id: int) -> bool:
    return user_id == utils.ADMIN_USER_ID


def normalize_code(raw: str) -> str:
    return raw.strip().upper()


def parse_currency(raw: str) -> CurrencySpec | None:
    cleaned = re.sub(r"\s+", "", raw.strip().lower())
    return CURRENCY_BY_ALIAS.get(cleaned)


def parse_positive_int(raw: str) -> int | None:
    cleaned = raw.strip().replace(",", "")
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if val > 0 else None


def parse_duration_seconds(raw: str | None) -> tuple[bool, int | None]:
    """유효 시간 문자열을 초 단위로 변환한다. (성공 여부, 초 또는 None=무제한)"""
    if raw is None:
        return True, None
    text = raw.strip()
    if text.lower() in _UNLIMITED_TOKENS:
        return True, None

    total = 0
    pos = 0
    compact = re.sub(r"\s+", "", text)
    for match in _DURATION_TOKEN_RE.finditer(compact):
        if match.start() != pos:
            return False, None
        num = int(match.group(1))
        unit = match.group(2).lower()
        total += num * _UNIT_SECONDS[unit]
        pos = match.end()

    if pos != len(compact) or total <= 0:
        return False, None
    return True, total


def parse_max_uses(raw: str | None) -> tuple[bool, int | None]:
    """최대 사용 개수 문자열을 정수로 변환한다. (성공 여부, 개수 또는 None=무제한)"""
    if raw is None:
        return True, None
    text = raw.strip().replace(",", "")
    if text.lower() in _UNLIMITED_TOKENS:
        return True, None
    match = _COUNT_TOKEN_RE.match(text)
    if not match:
        return False, None
    val = int(match.group(1))
    if val <= 0:
        return True, None
    return True, val


def format_duration_korean(seconds: int | None) -> str:
    if seconds is None:
        return "무제한"
    rem = int(seconds)
    parts: list[str] = []
    for unit_sec, label in ((86400, "일"), (3600, "시간"), (60, "분"), (1, "초")):
        if rem >= unit_sec:
            qty, rem = divmod(rem, unit_sec)
            parts.append(f"{qty}{label}")
    return " ".join(parts) or "0초"


def format_currency_choices() -> str:
    return " / ".join(f"`{c.name}`" for c in CURRENCIES)


# ── DB 초기화 및 원자적 CRUD (`scores.db` 내부 테이블 사용) ────────────
def init_redeem_db() -> None:
    conn = utils.get_db_connection()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS redeem_codes (
                code TEXT PRIMARY KEY,
                currency TEXT NOT NULL,
                amount INTEGER NOT NULL,
                max_uses INTEGER,
                used_count INTEGER NOT NULL DEFAULT 0,
                expires_at REAL,
                created_by TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS redeem_claims (
                code TEXT NOT NULL,
                user_id TEXT NOT NULL,
                claimed_at REAL NOT NULL,
                PRIMARY KEY (code, user_id),
                FOREIGN KEY (code) REFERENCES redeem_codes(code) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_redeem_codes_created
            ON redeem_codes (created_at DESC);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_redeem_code_sync(
    code: str,
    currency_key: str,
    amount: int,
    duration_seconds: int | None,
    max_uses: int | None,
    created_by: int,
) -> tuple[bool, str, dict[str, Any] | None]:
    now = time.time()
    expires_at = (now + duration_seconds) if duration_seconds is not None else None
    conn = utils.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM redeem_codes WHERE code = ?",
            (code,),
        ).fetchone()
        if exists is not None:
            conn.rollback()
            return False, f"이미 존재하는 리딤 코드입니다: `{code}`", None

        conn.execute(
            """
            INSERT INTO redeem_codes
                (code, currency, amount, max_uses, used_count, expires_at, created_by, created_at)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (code, currency_key, int(amount), max_uses, expires_at, str(created_by), now),
        )
        row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (code,)).fetchone()
        conn.commit()
        return True, f"리딤 코드 `{code}` 생성 완료!", dict(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _list_redeem_codes_sync() -> list[dict[str, Any]]:
    conn = utils.get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM redeem_codes ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _delete_redeem_code_sync(code: str) -> bool:
    conn = utils.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM redeem_codes WHERE code = ?", (code,))
        conn.execute("DELETE FROM redeem_claims WHERE code = ?", (code,))
        conn.commit()
        return cur.rowcount > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _purge_inactive_redeem_codes_sync() -> int:
    now = time.time()
    conn = utils.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT code FROM redeem_codes
            WHERE (expires_at IS NOT NULL AND expires_at <= ?)
               OR (max_uses IS NOT NULL AND used_count >= max_uses)
            """,
            (now,),
        ).fetchall()
        codes = [str(r["code"]) for r in rows]
        for c in codes:
            conn.execute("DELETE FROM redeem_claims WHERE code = ?", (c,))
            conn.execute("DELETE FROM redeem_codes WHERE code = ?", (c,))
        conn.commit()
        return len(codes)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rollback_claim_sync(code: str, uid: str) -> None:
    conn = utils.get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "DELETE FROM redeem_claims WHERE code = ? AND user_id = ?",
            (code, uid),
        )
        if cur.rowcount > 0:
            conn.execute(
                "UPDATE redeem_codes SET used_count = MAX(0, used_count - 1) WHERE code = ?",
                (code,),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("리딤 롤백 실패 (code=%s, user_id=%s)", code, uid)
    finally:
        conn.close()


def _credit_farm_currency_sync(uid: str, currency_key: str, amount: int) -> int:
    farm_db.init_farm_db()
    with farm_db.get_farm_conn() as fconn:
        fconn.execute("BEGIN IMMEDIATE")
        farm_db.ensure_profile(fconn, uid)
        if currency_key == "gold":
            fconn.execute(
                "UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?",
                (amount, uid),
            )
            bal = int(
                fconn.execute("SELECT gold FROM farm_profile WHERE user_id = ?", (uid,)).fetchone()["gold"]
            )
        elif currency_key == "fertilizer":
            fconn.execute(
                "UPDATE farm_profile SET fertilizer = fertilizer + ? WHERE user_id = ?",
                (amount, uid),
            )
            bal = int(
                fconn.execute(
                    "SELECT fertilizer FROM farm_profile WHERE user_id = ?", (uid,)
                ).fetchone()["fertilizer"]
            )
        else:
            raise ValueError(f"지원하지 않는 농장 재화: {currency_key}")
        fconn.commit()
        return bal


def _claim_redeem_code_sync(user_id: int, raw_code: str) -> tuple[bool, str, dict[str, Any] | None]:
    code = normalize_code(raw_code)
    if not code:
        return False, "리딤 코드를 입력해 주세요.", None

    uid = str(user_id)
    now = time.time()
    conn = utils.get_db_connection()
    spec: CurrencySpec | None = None
    amount = 0
    new_balance = 0

    try:
        utils._ensure_slot_ticket_column(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (code,)).fetchone()
        if row is None:
            conn.rollback()
            return False, f"존재하지 않는 리딤 코드입니다: `{code}`", None

        expires_at = row["expires_at"]
        if expires_at is not None and now >= float(expires_at):
            conn.rollback()
            return False, f"유효 기간이 만료된 리딤 코드입니다: `{code}`", None

        claimed = conn.execute(
            "SELECT 1 FROM redeem_claims WHERE code = ? AND user_id = ?",
            (code, uid),
        ).fetchone()
        if claimed is not None:
            conn.rollback()
            return False, f"이미 사용한 리딤 코드입니다: `{code}`", None

        max_uses = row["max_uses"]
        used_count = int(row["used_count"])
        if max_uses is not None and used_count >= int(max_uses):
            conn.rollback()
            return False, f"선착순 수량이 모두 소진된 리딤 코드입니다: `{code}`", None

        spec = CURRENCY_BY_KEY.get(str(row["currency"]))
        if spec is None:
            conn.rollback()
            return False, "알 수 없는 재화 유형이 설정된 코드입니다. 관리자에게 문의해 주세요.", None

        amount = int(row["amount"])

        conn.execute(
            "INSERT INTO redeem_claims (code, user_id, claimed_at) VALUES (?, ?, ?)",
            (code, uid, now),
        )
        conn.execute(
            "UPDATE redeem_codes SET used_count = used_count + 1 WHERE code = ?",
            (code,),
        )

        if spec.store == "scores":
            state = utils._read_user(conn, uid)
            before = dict(state)
            if spec.key == "score":
                utils.calculate_score(state)
            state[spec.key] = utils._coerce_int(state.get(spec.key), 0) + amount
            utils._write_changes(conn, uid, before, state)
            new_balance = int(state[spec.key])

        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, f"이미 사용한 리딤 코드입니다: `{code}`", None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    assert spec is not None
    if spec.store == "farm":
        try:
            new_balance = _credit_farm_currency_sync(uid, spec.key, amount)
        except Exception:
            _rollback_claim_sync(code, uid)
            raise

    return True, "수령 완료", {
        "code": code,
        "spec": spec,
        "amount": amount,
        "balance": new_balance,
    }


# ── 임베드 빌더 ──────────────────────────────────────────────────
def _format_code_status_line(row: dict[str, Any], now: float) -> str:
    code = str(row["code"])
    spec = CURRENCY_BY_KEY.get(str(row["currency"]))
    reward_txt = (
        f"{spec.emoji} **{spec.name}** `+{spec.format_amount(int(row['amount']))}`"
        if spec
        else f"`{row['currency']}` `+{int(row['amount']):,}`"
    )
    used = int(row["used_count"])
    max_uses = row["max_uses"]
    expires_at = row["expires_at"]

    is_expired = expires_at is not None and now >= float(expires_at)
    is_sold_out = max_uses is not None and used >= int(max_uses)
    if is_expired:
        badge = "⏰ 만료"
    elif is_sold_out:
        badge = "🚫 마감"
    else:
        badge = "🟢 진행중"

    uses_txt = f"{used}/{int(max_uses)}" if max_uses is not None else f"{used}/∞"
    exp_txt = f"<t:{int(expires_at)}:R>" if expires_at is not None else "무제한"
    return f"{badge} **`{code}`** · {reward_txt}\n└ 사용 `{uses_txt}` · 만료 {exp_txt}"


def _build_admin_panel_embed(codes: list[dict[str, Any]], note: str = "") -> discord.Embed:
    now = time.time()
    embed = discord.Embed(
        title="🎟️ 리딤 코드 관리 (관리자)",
        color=discord.Color.gold(),
    )
    if not codes:
        embed.description = "등록된 리딤 코드가 없습니다.\n아래 **[➕ 코드 생성]** 버튼으로 새 코드를 만들어 보세요."
    else:
        active_cnt = sum(
            1
            for r in codes
            if not (r["expires_at"] is not None and now >= float(r["expires_at"]))
            and not (r["max_uses"] is not None and int(r["used_count"]) >= int(r["max_uses"]))
        )
        embed.description = f"전체 `{len(codes)}개` · 진행중 `{active_cnt}개`"
        lines: list[str] = []
        total_len = 0
        for row in codes[:15]:
            line = _format_code_status_line(row, now)
            if total_len + len(line) + 1 > 1000:
                break
            lines.append(line)
            total_len += len(line) + 1
        if len(codes) > len(lines):
            lines.append(f"*… 외 {len(codes) - len(lines)}개*")
        embed.add_field(name="📋 코드 목록", value="\n".join(lines), inline=False)

    if note:
        embed.add_field(name="💬 처리 결과", value=note[:1000], inline=False)

    embed.set_footer(text=f"지원 재화: 점수 · 칩 · 부스터 · 티켓 · 골드 · 비료")
    return embed


def _build_created_embed(row: dict[str, Any], duration_seconds: int | None) -> discord.Embed:
    spec = CURRENCY_BY_KEY[str(row["currency"])]
    max_uses = row["max_uses"]
    expires_at = row["expires_at"]
    exp_txt = (
        f"<t:{int(expires_at)}:F> (<t:{int(expires_at)}:R>)"
        if expires_at is not None
        else "무제한"
    )
    uses_txt = f"{int(max_uses):,}명 (선착순)" if max_uses is not None else "무제한 (1인 1회)"
    embed = discord.Embed(title="✅ 리딤 코드 생성 완료", color=discord.Color.green())
    embed.add_field(name="코드", value=f"`{row['code']}`", inline=True)
    embed.add_field(
        name="보상",
        value=f"{spec.emoji} **{spec.name}** `+{spec.format_amount(int(row['amount']))}`",
        inline=True,
    )
    embed.add_field(name="수량 제한", value=uses_txt, inline=True)
    embed.add_field(
        name="유효 시간",
        value=f"{format_duration_korean(duration_seconds)} ({exp_txt})" if duration_seconds else "무제한",
        inline=False,
    )
    embed.set_footer(text="플레이어 입력: 손목걸고 리딤 <코드>")
    return embed


# ── 플레이어 입력 모달 & 런처 ─────────────────────────────────────
class RedeemInputModal(discord.ui.Modal, title="🎁 리딤 코드 입력"):
    code_input: discord.ui.TextInput = discord.ui.TextInput(
        label="리딤 코드",
        placeholder="예: WELCOME2027 (대소문자 구분 없음)",
        required=True,
        max_length=32,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, msg, info = await asyncio.to_thread(
            _claim_redeem_code_sync, interaction.user.id, self.code_input.value
        )
        if not ok or info is None:
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)
            return
        spec: CurrencySpec = info["spec"]
        await interaction.response.send_message(
            f"🎁 리딤 코드 **`{info['code']}`** 사용 완료!\n"
            f"{spec.emoji} **{spec.name} +{spec.format_amount(info['amount'])}** 지급 "
            f"(현재 보유: `{spec.format_amount(info['balance'])}`)",
            ephemeral=True,
        )


class RedeemPlayerLauncherView(discord.ui.View):
    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=PLAYER_LAUNCHER_TIMEOUT_SECONDS)
        self.author_id = author_id
        self.message: discord.Message | None = None

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
            self.message = None
        self.stop()

    @discord.ui.button(label="🎁 리딤 코드 입력", style=discord.ButtonStyle.success)
    async def open_modal_btn(
        self, interaction: discord.Interaction, _btn: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(RedeemInputModal())


# ── 관리자 Ephemeral 패널 (생성 모달 · 삭제 선택 · 정리) ──────────
class RedeemCreateModal(discord.ui.Modal, title="➕ 새 리딤 코드 생성"):
    code_input: discord.ui.TextInput = discord.ui.TextInput(
        label="리딤 코드 (공백 없이 최대 32자)",
        placeholder="예: WELCOME2027",
        required=True,
        max_length=32,
    )
    currency_input: discord.ui.TextInput = discord.ui.TextInput(
        label="재화 종류",
        placeholder="점수 / 칩 / 부스터 / 티켓 / 골드 / 비료",
        required=True,
        max_length=20,
    )
    amount_input: discord.ui.TextInput = discord.ui.TextInput(
        label="지급 수량",
        placeholder="예: 5000",
        required=True,
        max_length=12,
    )
    duration_input: discord.ui.TextInput = discord.ui.TextInput(
        label="유효 시간 (비우면 무제한)",
        placeholder="예: 30분, 24시간, 7일, 1d12h",
        required=False,
        max_length=24,
    )
    max_uses_input: discord.ui.TextInput = discord.ui.TextInput(
        label="최대 사용 개수 (비우면 무제한)",
        placeholder="예: 10 (선착순 10명)",
        required=False,
        max_length=12,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
            return

        code = normalize_code(self.code_input.value)
        if not code or len(code) > 32 or any(ch.isspace() for ch in code):
            await interaction.response.send_message(
                "❌ 코드는 공백 없이 1~32자로 입력해 주세요.", ephemeral=True
            )
            return

        spec = parse_currency(self.currency_input.value)
        if spec is None:
            await interaction.response.send_message(
                f"❌ 알 수 없는 재화입니다. 지원 재화: {format_currency_choices()}",
                ephemeral=True,
            )
            return

        amount = parse_positive_int(self.amount_input.value)
        if amount is None:
            await interaction.response.send_message(
                "❌ 지급 수량은 1 이상의 정수로 입력해 주세요.", ephemeral=True
            )
            return

        dur_ok, duration_seconds = parse_duration_seconds(self.duration_input.value)
        if not dur_ok:
            await interaction.response.send_message(
                "❌ 유효 시간 형식이 올바르지 않습니다. (예: `30분`, `24시간`, `7일`, `1d12h`, 비우면 무제한)",
                ephemeral=True,
            )
            return

        uses_ok, max_uses = parse_max_uses(self.max_uses_input.value)
        if not uses_ok:
            await interaction.response.send_message(
                "❌ 최대 사용 개수는 1 이상의 정수로 입력해 주세요. (비우면 무제한)",
                ephemeral=True,
            )
            return

        ok, msg, _ = await asyncio.to_thread(
            _create_redeem_code_sync,
            code,
            spec.key,
            amount,
            duration_seconds,
            max_uses,
            interaction.user.id,
        )
        codes = await asyncio.to_thread(_list_redeem_codes_sync)
        note = f"✅ {msg}" if ok else f"❌ {msg}"
        embed = _build_admin_panel_embed(codes, note=note)
        await interaction.response.edit_message(embed=embed, view=RedeemAdminView(codes))


class RedeemDeleteSelect(discord.ui.Select):
    def __init__(self, codes: list[dict[str, Any]]) -> None:
        now = time.time()
        options: list[discord.SelectOption] = []
        for row in codes[:25]:
            code = str(row["code"])
            spec = CURRENCY_BY_KEY.get(str(row["currency"]))
            reward = f"{spec.name} +{spec.format_amount(int(row['amount']))}" if spec else str(row["currency"])
            used = int(row["used_count"])
            max_u = row["max_uses"]
            uses_txt = f"{used}/{int(max_u)}" if max_u is not None else f"{used}/∞"
            is_expired = row["expires_at"] is not None and now >= float(row["expires_at"])
            is_sold_out = max_u is not None and used >= int(max_u)
            status = "만료" if is_expired else ("마감" if is_sold_out else "진행중")
            options.append(
                discord.SelectOption(
                    label=code,
                    value=code,
                    emoji=spec.emoji if spec else "🎟️",
                    description=f"[{status}] {reward} · 사용 {uses_txt}"[:100],
                )
            )
        super().__init__(
            placeholder="🗑️ 삭제할 리딤 코드를 선택하세요",
            options=options,
            min_values=1,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
            return
        target_code = self.values[0]
        deleted = await asyncio.to_thread(_delete_redeem_code_sync, target_code)
        codes = await asyncio.to_thread(_list_redeem_codes_sync)
        note = (
            f"🗑️ 리딤 코드 `{target_code}` 삭제 완료"
            if deleted
            else f"⚠️ 이미 삭제된 코드입니다: `{target_code}`"
        )
        embed = _build_admin_panel_embed(codes, note=note)
        await interaction.response.edit_message(embed=embed, view=RedeemAdminView(codes))


class RedeemAdminView(discord.ui.View):
    def __init__(self, codes: list[dict[str, Any]]) -> None:
        super().__init__(timeout=ADMIN_VIEW_TIMEOUT_SECONDS)
        if codes:
            self.add_item(RedeemDeleteSelect(codes))

    @discord.ui.button(label="➕ 코드 생성", style=discord.ButtonStyle.success, row=0)
    async def create_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
            return
        await interaction.response.send_modal(RedeemCreateModal())

    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
            return
        codes = await asyncio.to_thread(_list_redeem_codes_sync)
        embed = _build_admin_panel_embed(codes)
        await interaction.response.edit_message(embed=embed, view=RedeemAdminView(codes))

    @discord.ui.button(label="🧹 만료·마감 정리", style=discord.ButtonStyle.danger, row=0)
    async def purge_btn(self, interaction: discord.Interaction, _btn: discord.ui.Button) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 사용할 수 있습니다.", ephemeral=True)
            return
        removed = await asyncio.to_thread(_purge_inactive_redeem_codes_sync)
        codes = await asyncio.to_thread(_list_redeem_codes_sync)
        note = (
            f"🧹 만료·마감된 리딤 코드 `{removed}개`를 정리했습니다."
            if removed > 0
            else "정리할 만료·마감 코드가 없습니다."
        )
        embed = _build_admin_panel_embed(codes, note=note)
        await interaction.response.edit_message(embed=embed, view=RedeemAdminView(codes))


class RedeemAdminLauncherView(discord.ui.View):
    """공개 채널에 비밀 코드가 노출되지 않도록 Ephemeral 패널로 연결하는 관리자 런처."""

    def __init__(self, author_id: int) -> None:
        super().__init__(timeout=LAUNCHER_TIMEOUT_SECONDS)
        self.author_id = author_id
        self.message: discord.Message | None = None

    async def _delete_launcher(self, fallback: discord.Message | None = None) -> None:
        target = self.message or fallback
        if target is None:
            return
        self.message = None
        try:
            await target.delete()
        except (discord.NotFound, discord.HTTPException):
            pass

    async def on_timeout(self) -> None:
        await self._delete_launcher()
        self.stop()

    @discord.ui.button(label="🎟️ 리딤 관리 패널 열기", style=discord.ButtonStyle.primary)
    async def open_panel_btn(
        self, interaction: discord.Interaction, _btn: discord.ui.Button
    ) -> None:
        if not is_admin(interaction.user.id):
            await interaction.response.send_message("관리자만 열 수 있습니다.", ephemeral=True)
            return
        codes = await asyncio.to_thread(_list_redeem_codes_sync)
        embed = _build_admin_panel_embed(codes)
        await interaction.response.send_message(
            embed=embed, view=RedeemAdminView(codes), ephemeral=True
        )
        await self._delete_launcher(interaction.message)
        self.stop()


def _parse_optional_limits(
    opt1: str | None,
    opt2: str | None,
) -> tuple[bool, int | None, int | None, str]:
    """선택 인자 0~2개에서 (유효시간, 최대개수)를 유연하게 해석한다."""
    if opt1 is None and opt2 is None:
        return True, None, None, ""

    if opt2 is None:
        assert opt1 is not None
        if opt1.strip().lower() in _UNLIMITED_TOKENS:
            return True, None, None, ""
        dur_ok, dur = parse_duration_seconds(opt1)
        if dur_ok:
            return True, dur, None, ""
        uses_ok, uses = parse_max_uses(opt1)
        if uses_ok:
            return True, None, uses, ""
        return (
            False,
            None,
            None,
            "유효시간(`30분`, `24시간`, `7일`) 또는 개수(`10`, `10명`) 형식으로 입력해 주세요.",
        )

    # 두 인자 모두 전달된 경우: 기본 (유효시간, 개수) 시도 후, 반대 순서(개수, 유효시간)도 허용
    assert opt1 is not None
    d1_ok, d1 = parse_duration_seconds(opt1)
    u2_ok, u2 = parse_max_uses(opt2)
    if d1_ok and u2_ok:
        return True, d1, u2, ""

    u1_ok, u1 = parse_max_uses(opt1)
    d2_ok, d2 = parse_duration_seconds(opt2)
    if u1_ok and d2_ok:
        return True, d2, u1, ""

    return (
        False,
        None,
        None,
        "유효시간(`30분`, `24시간`, `7일`, `무제한`)과 개수(`10`, `무제한`)를 확인해 주세요.",
    )


class RedeemCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        init_redeem_db()

    @commands.command(name="리딤", aliases=["리딤코드", "쿠폰", "redeem"])
    async def redeem_cmd(self, ctx: commands.Context, code: str | None = None) -> None:
        if not code:
            view = RedeemPlayerLauncherView(ctx.author.id)
            msg = await ctx.send(
                f"🎁 {ctx.author.mention} `손목걸고 리딤 <코드>`로 바로 입력하거나 아래 버튼을 눌러주세요.",
                view=view,
            )
            view.message = msg
            return

        ok, err_msg, info = await asyncio.to_thread(_claim_redeem_code_sync, ctx.author.id, code)
        if not ok or info is None:
            await ctx.send(
                f"❌ {ctx.author.mention} {err_msg}",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        spec: CurrencySpec = info["spec"]
        await ctx.send(
            f"🎁 {ctx.author.mention} 리딤 코드 **`{info['code']}`** 사용 완료!\n"
            f"{spec.emoji} **{spec.name} +{spec.format_amount(info['amount'])}** 지급 "
            f"(현재 보유: `{spec.format_amount(info['balance'])}`)",
            delete_after=PUBLIC_RESULT_DELETE_SECONDS,
        )

    @commands.command(name="리딤관리", aliases=["리딤목록"])
    async def redeem_manage_cmd(self, ctx: commands.Context) -> None:
        if not is_admin(ctx.author.id):
            await ctx.send("관리자만 사용할 수 있는 명령어입니다.", delete_after=10)
            return
        view = RedeemAdminLauncherView(ctx.author.id)
        msg = await ctx.send(
            f"🛠️ {ctx.author.mention} 아래 버튼으로 리딤 관리 패널을 열어주세요. (나만 보기)",
            view=view,
        )
        view.message = msg

    @commands.command(name="리딤생성", aliases=["쿠폰생성"])
    async def redeem_create_cmd(
        self,
        ctx: commands.Context,
        raw_code: str | None = None,
        raw_currency: str | None = None,
        raw_amount: str | None = None,
        opt1: str | None = None,
        opt2: str | None = None,
    ) -> None:
        if not is_admin(ctx.author.id):
            await ctx.send("관리자만 사용할 수 있는 명령어입니다.", delete_after=10)
            return

        if not raw_code or not raw_currency or not raw_amount:
            await ctx.send(
                "사용법: `손목걸고 리딤생성 <코드> <재화> <수량> [유효시간] [개수]`\n"
                f"• 지원 재화: {format_currency_choices()}\n"
                "• 예시 1: `손목걸고 리딤생성 OPEN 칩 5000` *(시간·개수 무제한)*\n"
                "• 예시 2: `손목걸고 리딤생성 EVENT 골드 10000 24시간 10` *(24시간 · 선착순 10명)*\n"
                "• 예시 3: `손목걸고 리딤생성 GIFT 비료 5 10명` *(시간 무제한 · 선착순 10명)*",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        code = normalize_code(raw_code)
        if not code or len(code) > 32 or any(ch.isspace() for ch in code):
            await ctx.send(
                "❌ 코드는 공백 없이 1~32자로 입력해 주세요.",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        spec = parse_currency(raw_currency)
        if spec is None:
            await ctx.send(
                f"❌ 알 수 없는 재화입니다. 지원 재화: {format_currency_choices()}",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        amount = parse_positive_int(raw_amount)
        if amount is None:
            await ctx.send(
                "❌ 지급 수량은 1 이상의 정수로 입력해 주세요.",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        ok_lim, duration_seconds, max_uses, lim_err = _parse_optional_limits(opt1, opt2)
        if not ok_lim:
            await ctx.send(f"❌ {lim_err}", delete_after=PUBLIC_ERROR_DELETE_SECONDS)
            return

        ok, msg, row = await asyncio.to_thread(
            _create_redeem_code_sync,
            code,
            spec.key,
            amount,
            duration_seconds,
            max_uses,
            ctx.author.id,
        )
        if not ok or row is None:
            await ctx.send(f"❌ {msg}", delete_after=PUBLIC_ERROR_DELETE_SECONDS)
            return

        await ctx.send(
            embed=_build_created_embed(row, duration_seconds),
            delete_after=60,
        )

    @commands.command(name="리딤삭제", aliases=["쿠폰삭제"])
    async def redeem_delete_cmd(self, ctx: commands.Context, raw_code: str | None = None) -> None:
        if not is_admin(ctx.author.id):
            await ctx.send("관리자만 사용할 수 있는 명령어입니다.", delete_after=10)
            return
        if not raw_code:
            await ctx.send(
                "사용법: `손목걸고 리딤삭제 <코드>`",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )
            return

        code = normalize_code(raw_code)
        deleted = await asyncio.to_thread(_delete_redeem_code_sync, code)
        if deleted:
            await ctx.send(f"🗑️ 리딤 코드 `{code}`를 삭제했습니다.", delete_after=30)
        else:
            await ctx.send(
                f"❌ 존재하지 않는 리딤 코드입니다: `{code}`",
                delete_after=PUBLIC_ERROR_DELETE_SECONDS,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RedeemCog(bot))
