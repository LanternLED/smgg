"""농사·요리·24시간 경매장 전용 SQLite 저장소 (`farm.db`).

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
    AUCTION_DURATION_SECONDS,
    CROPS,
    DEFAULT_UNLOCKED_TOOLS,
    NPC_BUY_MARKUP,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    STARTING_PLOTS,
)
from farm_engine import (
    calc_auction_unsold_rate,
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
                avg_hardy INTEGER NOT NULL DEFAULT 20,
                unit_value INTEGER NOT NULL DEFAULT 0,
                display_name TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, item_type, item_id)
            );

            CREATE TABLE IF NOT EXISTS auction_listings (
                listing_id INTEGER PRIMARY KEY AUTOINCREMENT,
                seller_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                qty INTEGER NOT NULL,
                unit_price INTEGER NOT NULL,
                avg_quality INTEGER NOT NULL DEFAULT 25,
                avg_hardy INTEGER NOT NULL DEFAULT 20,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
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
        # 기존 farm.db 호환 마이그레이션: farm_inventory에 avg_hardy 컬럼이 없으면 추가
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(farm_inventory)").fetchall()]
        if "avg_hardy" not in cols:
            conn.execute("ALTER TABLE farm_inventory ADD COLUMN avg_hardy INTEGER NOT NULL DEFAULT 20")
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
                "INSERT OR IGNORE INTO farm_plots (user_id, slot_idx, fallow_since) VALUES (?, ?, ?)",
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
    hardy: int = 20,
    unit_value: int = 0,
    display_name: str = "",
) -> None:
    if qty <= 0:
        return
    uid = str(user_id)
    row = conn.execute(
        """
        SELECT qty, avg_quality, avg_hardy, unit_value, display_name
        FROM farm_inventory
        WHERE user_id = ? AND item_type = ? AND item_id = ?
        """,
        (uid, item_type, item_id),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO farm_inventory
                (user_id, item_type, item_id, qty, avg_quality, avg_hardy, unit_value, display_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, item_type, item_id, qty, quality, hardy, unit_value, display_name),
        )
    else:
        old_qty = int(row["qty"])
        new_qty = old_qty + qty
        new_q = int(round((old_qty * int(row["avg_quality"]) + qty * quality) / new_qty))
        new_h = int(round((old_qty * int(row["avg_hardy"]) + qty * hardy) / new_qty))
        new_val = unit_value if unit_value > 0 else int(row["unit_value"])
        new_name = display_name or str(row["display_name"])
        conn.execute(
            """
            UPDATE farm_inventory
            SET qty = ?, avg_quality = ?, avg_hardy = ?, unit_value = ?, display_name = ?
            WHERE user_id = ? AND item_type = ? AND item_id = ?
            """,
            (new_qty, new_q, new_h, new_val, new_name, uid, item_type, item_id),
        )


def consume_inventory_item(
    conn: sqlite3.Connection,
    user_id: str,
    item_type: str,
    item_id: str,
    qty: int,
) -> tuple[int, int] | None:
    """수량만큼 차감하고 (avg_quality, avg_hardy)를 반환한다. 부족하면 None."""
    uid = str(user_id)
    row = conn.execute(
        "SELECT qty, avg_quality, avg_hardy FROM farm_inventory WHERE user_id = ? AND item_type = ? AND item_id = ?",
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
    return int(row["avg_quality"]), int(row["avg_hardy"])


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


def settle_expired_auctions(conn: sqlite3.Connection, seller_id: str, now_ts: float) -> list[str]:
    """24시간이 지나 유찰된 경매장 출품 묶음을 강인함 보호율(50~100%)로 정산한다."""
    logs: list[str] = []
    rows = conn.execute(
        "SELECT * FROM auction_listings WHERE seller_id = ? AND status = 'open' AND expires_at <= ?",
        (str(seller_id), now_ts),
    ).fetchall()
    for row in rows:
        cid = str(row["crop_id"])
        qty = int(row["qty"])
        hardy = int(row["avg_hardy"])
        rate = calc_auction_unsold_rate(hardy)
        payout = max(1, int(round(CROPS[cid].base_price * qty * rate)))
        conn.execute("UPDATE auction_listings SET status = 'expired_npc' WHERE listing_id = ?", (row["listing_id"],))
        conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (payout, str(seller_id)))
        pct = int(round(rate * 100))
        logs.append(
            f"🏛️ 경매 #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
            f"유찰 정산 (+{payout:,}G · 강인함 보호 {pct}%)"
        )
    return logs


def settle_user_farm(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    now_ts: float | None = None,
    today: date | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """유저의 모든 밭, 만료된 경매 출품, 만료된 NPC 조달 주문을 지연 정산한다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    day = today or date.today()
    weather = get_daily_weather(day)

    profile = ensure_profile(conn, uid, now)
    upgrades: dict[str, int] = profile["upgrades"]
    gold = int(profile["gold"])
    fert = int(profile["fertilizer"])
    streak = int(profile["auto_delivery_streak"])
    logs: list[str] = []

    rows = conn.execute(
        "SELECT * FROM farm_plots WHERE user_id = ? ORDER BY slot_idx",
        (uid,),
    ).fetchall()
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
    auto_count_total = 0
    auto_gold_total = 0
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
            auto_count_total += summary.cycles_completed
            auto_gold_total += summary.gold_delta
            gold += summary.gold_delta
            fert += summary.fertilizer_gained
            for cid, (qty, avg_q, avg_h) in summary.crops_harvested.items():
                add_inventory_item(
                    conn,
                    uid,
                    "crop",
                    cid,
                    qty,
                    quality=avg_q,
                    hardy=avg_h,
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

    if auto_occurred:
        sign = "+" if auto_gold_total >= 0 else ""
        logs.append(f"🤖 자동 농사 총 {auto_count_total}회 정산 ({sign}{auto_gold_total:,}G)")
        today_str = day.isoformat()
        if profile.get("last_auto_delivery_date") != today_str and upgrades.get("auto_delivery", 0) > 0:
            streak += 1
            conn.execute(
                "UPDATE farm_profile SET gold = ?, fertilizer = ?, auto_delivery_streak = ?, "
                "last_auto_delivery_date = ? WHERE user_id = ?",
                (gold, fert, streak, today_str, uid),
            )
        else:
            conn.execute(
                "UPDATE farm_profile SET gold = ?, fertilizer = ? WHERE user_id = ?",
                (gold, fert, uid),
            )

    # 만료된 경매장 출품 정산
    logs.extend(settle_expired_auctions(conn, uid, now))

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
            hardy=20,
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


def plant_crops_batch(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str,
    count: int,
    *,
    now_ts: float | None = None,
) -> tuple[int, str]:
    """빈 밭에 최대 count칸까지 선택한 작물을 일괄/절반/1칸 심는다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    crop = CROPS[crop_id]
    empty_plots = conn.execute(
        "SELECT * FROM farm_plots WHERE user_id = ? AND crop_id IS NULL ORDER BY slot_idx",
        (uid,),
    ).fetchall()
    if not empty_plots:
        return 0, "비어 있는 밭이 없습니다."

    gold = int(profile["gold"])
    affordable = gold // crop.seed_cost if crop.seed_cost > 0 else len(empty_plots)
    target_n = min(max(1, count), len(empty_plots), affordable)
    if target_n <= 0:
        return 0, f"골드가 부족합니다. (씨앗 1개: {crop.seed_cost}G, 보유: {gold:,}G)"

    grow_sec = calc_effective_grow_seconds(crop_id, profile["upgrades"])
    total_cost = target_n * crop.seed_cost
    max_fallow = 0.0

    for p in empty_plots[:target_n]:
        fallow_sec = (now - float(p["fallow_since"])) if p["fallow_since"] is not None else 0.0
        f_bonus = calc_fallow_bonus(fallow_sec, is_manual=True)
        max_fallow = max(max_fallow, f_bonus)
        conn.execute(
            """
            UPDATE farm_plots
            SET crop_id = ?, planted_at = ?, ready_at = ?, fallow_since = NULL, fallow_bonus = ?, fertilized = 0
            WHERE user_id = ? AND slot_idx = ?
            """,
            (crop_id, now, now + grow_sec, f_bonus, uid, int(p["slot_idx"])),
        )

    conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (total_cost, uid))
    fallow_txt = f" (최대 휴작 +{int(round(max_fallow * 100))}%)" if max_fallow >= 0.01 else ""
    return target_n, f"🌱 {crop.emoji} **{crop.name}** `{target_n}칸` 심기 완료! (-{total_cost:,}G){fallow_txt}"


def create_auction_listing(
    conn: sqlite3.Connection,
    seller_id: str,
    crop_id: str,
    qty: int,
    unit_price: int,
    *,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """농작물 묶음을 24시간 경매장에 출품한다."""
    uid = str(seller_id)
    now = now_ts if now_ts is not None else time.time()
    if qty <= 0 or unit_price <= 0:
        return False, "수량과 단가는 1 이상이어야 합니다."
    consumed = consume_inventory_item(conn, uid, "crop", crop_id, qty)
    if consumed is None:
        return False, f"{CROPS[crop_id].name} 보유 수량이 부족합니다."
    avg_q, avg_h = consumed
    conn.execute(
        """
        INSERT INTO auction_listings
            (seller_id, crop_id, qty, unit_price, avg_quality, avg_hardy, created_at, expires_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (uid, crop_id, qty, unit_price, avg_q, avg_h, now, now + AUCTION_DURATION_SECONDS),
    )
    return (
        True,
        f"🏛️ {CROPS[crop_id].emoji} **{CROPS[crop_id].name} ×{qty}** 경매장 24시간 출품! "
        f"(개당 `{unit_price:,}G` · 총 `{unit_price * qty:,}G`)",
    )


def buy_crop_from_auction(
    conn: sqlite3.Connection,
    buyer_id: str,
    crop_id: str,
    qty: int,
    *,
    now_ts: float | None = None,
) -> tuple[int, int, str]:
    """경매장에서 저렴한 유저 매물부터 최대 qty개 구매한다. 반환: (구매 수량, 지불 골드, 메시지)."""
    uid = str(buyer_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    gold = int(profile["gold"])

    listings = conn.execute(
        """
        SELECT * FROM auction_listings
        WHERE crop_id = ? AND status = 'open' AND expires_at > ? AND seller_id != ?
        ORDER BY unit_price ASC, listing_id ASC
        """,
        (crop_id, now, uid),
    ).fetchall()

    bought = 0
    spent = 0
    rem = qty
    for row in listings:
        if rem <= 0:
            break
        uprice = int(row["unit_price"])
        avail = int(row["qty"])
        max_afford = gold // uprice if uprice > 0 else avail
        take = min(rem, avail, max_afford)
        if take <= 0:
            break

        cost = take * uprice
        gold -= cost
        spent += cost
        bought += take
        rem -= take

        if take >= avail:
            conn.execute(
                "UPDATE auction_listings SET qty = 0, status = 'sold' WHERE listing_id = ?",
                (row["listing_id"],),
            )
        else:
            conn.execute("UPDATE auction_listings SET qty = qty - ? WHERE listing_id = ?", (take, row["listing_id"]))

        ensure_profile(conn, str(row["seller_id"]), now)
        conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (cost, str(row["seller_id"])))
        add_inventory_item(
            conn,
            uid,
            "crop",
            crop_id,
            take,
            quality=int(row["avg_quality"]),
            hardy=int(row["avg_hardy"]),
            unit_value=CROPS[crop_id].base_price,
            display_name=CROPS[crop_id].name,
        )

    if bought > 0:
        conn.execute("UPDATE farm_profile SET gold = ? WHERE user_id = ?", (gold, uid))
        return (
            bought,
            spent,
            f"🏛️ 경매장에서 {CROPS[crop_id].emoji} **{CROPS[crop_id].name} ×{bought}** 구매 완료! (-{spent:,}G)",
        )
    return 0, 0, "경매장에 구매 가능한 유저 매물이 없거나 골드가 부족합니다."


def create_market_order(
    conn: sqlite3.Connection,
    buyer_id: str,
    crop_id: str,
    qty: int,
    *,
    instant: bool = False,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """요리사 NPC 120% 작물 조달 (기본 2시간 대기 / instant=True 시 즉시 긴급도매)."""
    uid = str(buyer_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    crop = CROPS[crop_id]
    unit_price = max(1, int(round(crop.base_price * NPC_BUY_MARKUP)))
    total_cost = unit_price * qty

    if int(profile["gold"]) < total_cost:
        return False, f"골드가 부족합니다. (필요: {total_cost:,}G, 보유: {profile['gold']:,}G)"

    conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (total_cost, uid))
    if instant:
        add_inventory_item(
            conn,
            uid,
            "crop",
            crop_id,
            qty,
            quality=25,
            hardy=20,
            unit_value=crop.base_price,
            display_name=crop.name,
        )
        return (
            True,
            f"⚡ 긴급도매 완료! {crop.emoji} **{crop.name} ×{qty}** 즉시 입고 (-{total_cost:,}G · 기본가 120%)",
        )

    conn.execute(
        """
        INSERT INTO market_orders (buyer_id, crop_id, qty, unit_price, created_at, npc_ready_at, status)
        VALUES (?, ?, ?, ?, ?, ?, 'open')
        """,
        (uid, crop_id, qty, unit_price, now, now + NPC_WAIT_SECONDS),
    )
    return (
        True,
        f"📦 NPC 상단 {crop.emoji} **{crop.name} ×{qty}** 주문 완료 (-{total_cost:,}G · 기본가 120%)\n"
        f"2시간 뒤 배송됩니다. (칩으로 대기 단축 가능)",
    )


def assign_new_commission(
    conn: sqlite3.Connection,
    user_id: str,
    unlocked_tools: list[str],
    *,
    rng: random.Random | None = None,
) -> str:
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
