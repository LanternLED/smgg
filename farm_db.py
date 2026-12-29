"""농사·요리·거래 전용 SQLite 저장소 (`farm.db`).

기존 `scores.db`와 물리적으로 분리해 라이브 봇 DB 안전성을 보장하며,
WAL 모드와 BEGIN IMMEDIATE 트랜잭션으로 동시 접근을 안전하게 처리한다.
"""

from datetime import date
import json
import random
import sqlite3
import time
from typing import Any

from farm_data import (
    CROPS,
    DEFAULT_UNLOCKED_TOOLS,
    NPC_BUY_MARKUP,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    STARTING_PLOTS,
)
from farm_engine import (
    calc_effective_grow_seconds,
    calc_fallow_bonus,
    get_daily_weather,
    settle_plot_auto,
)

FARM_DB_PATH = "farm.db"


def get_farm_conn(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or FARM_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_farm_db(db_path: str | None = None) -> None:
    with get_farm_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS farm_profile (
                user_id TEXT PRIMARY KEY,
                gold INTEGER NOT NULL DEFAULT 100,
                plots_unlocked INTEGER NOT NULL DEFAULT 2,
                upgrades_json TEXT NOT NULL DEFAULT '{}',
                tools_json TEXT NOT NULL DEFAULT '["pan","pot","cauldron"]',
                fertilizer INTEGER NOT NULL DEFAULT 0,
                auto_delivery_streak INTEGER NOT NULL DEFAULT 0,
                last_auto_delivery_date TEXT,
                codex_json TEXT NOT NULL DEFAULT '[]'
            );

            CREATE TABLE IF NOT EXISTS farm_plots (
                user_id TEXT NOT NULL,
                slot_idx INTEGER NOT NULL,
                crop_id TEXT,
                planted_at REAL,
                ready_at REAL,
                fallow_since REAL,
                fallow_bonus REAL NOT NULL DEFAULT 0.0,
                weather_care_date TEXT,
                fertilized INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, slot_idx)
            );

            CREATE TABLE IF NOT EXISTS farm_breeds (
                user_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                taste INTEGER NOT NULL DEFAULT 20,
                hardy INTEGER NOT NULL DEFAULT 20,
                yield_stat INTEGER NOT NULL DEFAULT 20,
                reroll_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, crop_id)
            );

            CREATE TABLE IF NOT EXISTS farm_inventory (
                user_id TEXT NOT NULL,
                item_type TEXT NOT NULL,
                item_id TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 0,
                avg_quality INTEGER NOT NULL DEFAULT 25,
                unit_value INTEGER NOT NULL DEFAULT 0,
                display_name TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, item_type, item_id)
            );

            CREATE TABLE IF NOT EXISTS market_orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                buyer_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                qty INTEGER NOT NULL,
                unit_price INTEGER NOT NULL,
                created_at REAL NOT NULL,
                npc_ready_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
            );

            CREATE TABLE IF NOT EXISTS kitchen_commissions (
                user_id TEXT PRIMARY KEY,
                recipe_id TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                history_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL
            );
            """
        )
        conn.commit()


def ensure_profile(conn: sqlite3.Connection, user_id: str, now_ts: float | None = None) -> dict[str, Any]:
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    row = conn.execute("SELECT * FROM farm_profile WHERE user_id = ?", (uid,)).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO farm_profile (user_id, gold, plots_unlocked, upgrades_json, tools_json, codex_json)
            VALUES (?, 100, ?, '{}', ?, '[]')
            """,
            (uid, STARTING_PLOTS, json.dumps(list(DEFAULT_UNLOCKED_TOOLS))),
        )
        for idx in range(1, STARTING_PLOTS + 1):
            conn.execute(
                """
                INSERT OR IGNORE INTO farm_plots (user_id, slot_idx, fallow_since)
                VALUES (?, ?, ?)
                """,
                (uid, idx, now),
            )
        row = conn.execute("SELECT * FROM farm_profile WHERE user_id = ?", (uid,)).fetchone()

    data = dict(row)
    data["upgrades"] = json.loads(data["upgrades_json"] or "{}")
    data["tools"] = json.loads(data["tools_json"] or "[]")
    data["codex"] = json.loads(data["codex_json"] or "[]")
    return data


def get_breed_stats(conn: sqlite3.Connection, user_id: str, crop_id: str) -> dict[str, int]:
    row = conn.execute(
        "SELECT taste, hardy, yield_stat, reroll_count FROM farm_breeds WHERE user_id = ? AND crop_id = ?",
        (str(user_id), crop_id),
    ).fetchone()
    if row is None:
        return {"taste": 20, "hardy": 20, "yield_stat": 20, "reroll_count": 0}
    return {
        "taste": int(row["taste"]),
        "hardy": int(row["hardy"]),
        "yield_stat": int(row["yield_stat"]),
        "reroll_count": int(row["reroll_count"]),
    }


def save_breed_stats(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str,
    stats: dict[str, int],
    reroll_count: int,
) -> None:
    conn.execute(
        """
        INSERT INTO farm_breeds (user_id, crop_id, taste, hardy, yield_stat, reroll_count)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, crop_id) DO UPDATE SET
            taste = excluded.taste,
            hardy = excluded.hardy,
            yield_stat = excluded.yield_stat,
            reroll_count = excluded.reroll_count
        """,
        (
            str(user_id),
            crop_id,
            int(stats["taste"]),
            int(stats["hardy"]),
            int(stats["yield_stat"]),
            int(reroll_count),
        ),
    )


def add_inventory_item(
    conn: sqlite3.Connection,
    user_id: str,
    item_type: str,
    item_id: str,
    qty: int,
    *,
    quality: int = 25,
    unit_value: int = 0,
    display_name: str = "",
) -> None:
    if qty <= 0:
        return
    uid = str(user_id)
    row = conn.execute(
        """
        SELECT qty, avg_quality, unit_value, display_name
        FROM farm_inventory
        WHERE user_id = ? AND item_type = ? AND item_id = ?
        """,
        (uid, item_type, item_id),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO farm_inventory
                (user_id, item_type, item_id, qty, avg_quality, unit_value, display_name)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, item_type, item_id, qty, quality, unit_value, display_name),
        )
    else:
        old_qty = int(row["qty"])
        new_qty = old_qty + qty
        new_q = int(round((old_qty * int(row["avg_quality"]) + qty * quality) / new_qty))
        new_val = unit_value if unit_value > 0 else int(row["unit_value"])
        new_name = display_name or str(row["display_name"])
        conn.execute(
            """
            UPDATE farm_inventory
            SET qty = ?, avg_quality = ?, unit_value = ?, display_name = ?
            WHERE user_id = ? AND item_type = ? AND item_id = ?
            """,
            (new_qty, new_q, new_val, new_name, uid, item_type, item_id),
        )


def consume_inventory_item(
    conn: sqlite3.Connection,
    user_id: str,
    item_type: str,
    item_id: str,
    qty: int,
) -> int | None:
    """수량만큼 차감하고 해당 아이템의 평균 품질을 반환한다. 부족하면 None."""
    uid = str(user_id)
    row = conn.execute(
        "SELECT qty, avg_quality FROM farm_inventory WHERE user_id = ? AND item_type = ? AND item_id = ?",
        (uid, item_type, item_id),
    ).fetchone()
    if row is None or int(row["qty"]) < qty:
        return None
    rem = int(row["qty"]) - qty
    if rem <= 0:
        conn.execute(
            "DELETE FROM farm_inventory WHERE user_id = ? AND item_type = ? AND item_id = ?",
            (uid, item_type, item_id),
        )
    else:
        conn.execute(
            "UPDATE farm_inventory SET qty = ? WHERE user_id = ? AND item_type = ? AND item_id = ?",
            (rem, uid, item_type, item_id),
        )
    return int(row["avg_quality"])


def get_inventory(conn: sqlite3.Connection, user_id: str, item_type: str | None = None) -> list[dict[str, Any]]:
    if item_type:
        rows = conn.execute(
            "SELECT * FROM farm_inventory WHERE user_id = ? AND item_type = ? AND qty > 0 ORDER BY item_id",
            (str(user_id), item_type),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM farm_inventory WHERE user_id = ? AND qty > 0 ORDER BY item_type, item_id",
            (str(user_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def settle_user_farm(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    now_ts: float | None = None,
    today: date | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """유저의 모든 밭과 만료된 NPC 조달 주문을 지연 정산하고 최신 상태를 반환한다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    day = today or date.today()
    weather = get_daily_weather(day)

    profile = ensure_profile(conn, uid, now)
    upgrades: dict[str, int] = profile["upgrades"]
    gold = int(profile["gold"])
    streak = int(profile["auto_delivery_streak"])
    logs: list[str] = []

    rows = conn.execute(
        "SELECT * FROM farm_plots WHERE user_id = ? ORDER BY slot_idx",
        (uid,),
    ).fetchall()

    # 부족한 슬롯 자동 보정
    existing_slots = {int(r["slot_idx"]) for r in rows}
    for idx in range(1, int(profile["plots_unlocked"]) + 1):
        if idx not in existing_slots:
            conn.execute(
                "INSERT INTO farm_plots (user_id, slot_idx, fallow_since) VALUES (?, ?, ?)",
                (uid, idx, now),
            )
    rows = conn.execute(
        "SELECT * FROM farm_plots WHERE user_id = ? ORDER BY slot_idx",
        (uid,),
    ).fetchall()

    auto_occurred = False
    for r in rows:
        if r["crop_id"] is None or r["ready_at"] is None:
            continue
        breed = get_breed_stats(conn, uid, str(r["crop_id"]))
        summary = settle_plot_auto(
            crop_id=str(r["crop_id"]),
            planted_at=float(r["planted_at"]) if r["planted_at"] is not None else None,
            ready_at=float(r["ready_at"]),
            breed_stats=breed,
            upgrades=upgrades,
            weather=weather,
            now_ts=now,
            wallet_gold=gold,
            auto_delivery_streak=streak,
        )
        if summary.cycles_completed > 0:
            auto_occurred = True
            gold += summary.gold_delta
            for cid, (qty, avg_q) in summary.crops_harvested.items():
                add_inventory_item(
                    conn,
                    uid,
                    "crop",
                    cid,
                    qty,
                    quality=avg_q,
                    unit_value=CROPS[cid].base_price,
                    display_name=CROPS[cid].name,
                )
            conn.execute(
                """
                UPDATE farm_plots
                SET crop_id = ?, planted_at = ?, ready_at = ?, fallow_since = ?,
                    fallow_bonus = ?, fertilized = 0
                WHERE user_id = ? AND slot_idx = ?
                """,
                (
                    summary.new_crop_id,
                    summary.new_planted_at,
                    summary.new_ready_at,
                    summary.new_fallow_since,
                    summary.new_fallow_bonus,
                    uid,
                    int(r["slot_idx"]),
                ),
            )
            crop_name = CROPS[str(r["crop_id"])].name
            sign = "+" if summary.gold_delta >= 0 else ""
            logs.append(
                f"🤖 {r['slot_idx']}번 밭 {crop_name} 자동 {summary.cycles_completed}회 정산 ({sign}{summary.gold_delta}G)"
            )

    if auto_occurred:
        today_str = day.isoformat()
        if profile.get("last_auto_delivery_date") != today_str and upgrades.get("auto_delivery", 0) > 0:
            streak += 1
            conn.execute(
                "UPDATE farm_profile SET gold = ?, auto_delivery_streak = ?, "
                "last_auto_delivery_date = ? WHERE user_id = ?",
                (gold, streak, today_str, uid),
            )
        else:
            conn.execute("UPDATE farm_profile SET gold = ? WHERE user_id = ?", (gold, uid))

    # 만료된 NPC 조달 주문 자동 완료 처리
    expired_orders = conn.execute(
        "SELECT * FROM market_orders WHERE buyer_id = ? AND status = 'open' AND npc_ready_at <= ?",
        (uid, now),
    ).fetchall()
    for order in expired_orders:
        cid = str(order["crop_id"])
        qty = int(order["qty"])
        conn.execute("UPDATE market_orders SET status = 'npc_filled' WHERE order_id = ?", (order["order_id"],))
        add_inventory_item(
            conn,
            uid,
            "crop",
            cid,
            qty,
            quality=25,
            unit_value=CROPS[cid].base_price,
            display_name=CROPS[cid].name,
        )
        logs.append(f"🚚 NPC 상단에서 {CROPS[cid].emoji} {CROPS[cid].name} ×{qty} 조달 완료!")

    updated_profile = ensure_profile(conn, uid, now)
    updated_plots = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM farm_plots WHERE user_id = ? ORDER BY slot_idx",
            (uid,),
        ).fetchall()
    ]
    return updated_profile, updated_plots, logs


def plant_crop_in_slot(
    conn: sqlite3.Connection,
    user_id: str,
    slot_idx: int,
    crop_id: str,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    crop = CROPS[crop_id]

    plot = conn.execute(
        "SELECT * FROM farm_plots WHERE user_id = ? AND slot_idx = ?",
        (uid, slot_idx),
    ).fetchone()
    if plot is None:
        return False, "존재하지 않는 밭 슬롯입니다."
    if plot["crop_id"] is not None:
        return False, f"{slot_idx}번 밭에는 이미 작물이 자라고 있습니다."
    if int(profile["gold"]) < crop.seed_cost:
        return False, f"골드가 부족합니다. (씨앗 비용: {crop.seed_cost}G, 보유: {profile['gold']}G)"

    fallow_sec = (now - float(plot["fallow_since"])) if plot["fallow_since"] is not None else 0.0
    fallow_bonus = calc_fallow_bonus(fallow_sec, is_manual=True)
    grow_sec = calc_effective_grow_seconds(crop_id, profile["upgrades"])

    conn.execute(
        "UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?",
        (crop.seed_cost, uid),
    )
    conn.execute(
        """
        UPDATE farm_plots
        SET crop_id = ?, planted_at = ?, ready_at = ?, fallow_since = NULL, fallow_bonus = ?, fertilized = 0
        WHERE user_id = ? AND slot_idx = ?
        """,
        (crop_id, now, now + grow_sec, fallow_bonus, uid, slot_idx),
    )
    bonus_txt = f" (휴작 보너스 +{int(round(fallow_bonus * 100))}%!)" if fallow_bonus >= 0.01 else ""
    return True, f"{slot_idx}번 밭에 {crop.emoji} **{crop.name}** 심기 완료! (-{crop.seed_cost}G){bonus_txt}"


def create_market_order(
    conn: sqlite3.Connection,
    buyer_id: str,
    crop_id: str,
    qty: int,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    uid = str(buyer_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    crop = CROPS[crop_id]
    unit_price = max(1, int(round(crop.base_price * NPC_BUY_MARKUP)))
    total_cost = unit_price * qty

    if int(profile["gold"]) < total_cost:
        return False, f"골드가 부족합니다. (필요: {total_cost:,}G, 보유: {profile['gold']:,}G)"

    conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (total_cost, uid))
    conn.execute(
        """
        INSERT INTO market_orders (buyer_id, crop_id, qty, unit_price, created_at, npc_ready_at, status)
        VALUES (?, ?, ?, ?, ?, ?, 'open')
        """,
        (uid, crop_id, qty, unit_price, now, now + NPC_WAIT_SECONDS),
    )
    return (
        True,
        f"📦 {crop.emoji} **{crop.name} ×{qty}** 조달 요청 등록 (-{total_cost:,}G)\n"
        f"유저 납품이 없으면 **2시간 후 NPC 상단**이 배송합니다. (칩으로 즉시 단축 가능)",
    )


def assign_new_commission(
    conn: sqlite3.Connection,
    user_id: str,
    unlocked_tools: list[str],
    *,
    rng: random.Random | None = None,
) -> str:
    """해금된 도구로 만들 수 있는 시그니처 레시피 중 하나를 의뢰로 배정한다."""
    uid = str(user_id)
    tool_set = set(unlocked_tools)
    candidates = [
        rid
        for rid, rec in SIGNATURE_RECIPES.items()
        if all(tid in tool_set for _, tid in rec.steps)
    ]
    if not candidates:
        candidates = list(SIGNATURE_RECIPES.keys())
    r = rng or random.Random()
    chosen = r.choice(candidates)
    conn.execute(
        """
        INSERT INTO kitchen_commissions (user_id, recipe_id, attempts, history_json, created_at)
        VALUES (?, ?, 0, '[]', ?)
        ON CONFLICT(user_id) DO UPDATE SET
            recipe_id = excluded.recipe_id,
            attempts = 0,
            history_json = '[]',
            created_at = excluded.created_at
        """,
        (uid, chosen, time.time()),
    )
    return chosen
