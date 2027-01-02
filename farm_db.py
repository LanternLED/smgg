"""농사·요리·24시간 경매장 전용 SQLite 저장소 (`farm.db`).

기존 `scores.db`와 물리적으로 분리해 라이브 봇 DB 안전성을 보장하며,
WAL 모드와 BEGIN IMMEDIATE 트랜잭션으로 동시 접근을 안전하게 처리한다.
"""

from collections import defaultdict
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
    FERTILIZER_CROP_COST,
    NOTIFICATION_LOG_LIMIT,
    NPC_BUY_MARKUP,
    NPC_WAIT_SECONDS,
    SIGNATURE_RECIPES,
    STARTING_PLOTS,
    auction_bundle_capacity,
    auction_slot_capacity,
    format_duration,
)
from farm_engine import (
    calc_auction_unsold_payout,
    calc_auction_unsold_rate,
    calc_auto_sale_duration_seconds,
    calc_crop_listing_unit_price,
    calc_effective_grow_seconds,
    calc_fallow_bonus,
    calc_npc_buyer_payout,
    get_daily_weather,
    resolve_planting_climate_mode,
    roll_npc_auction_visit,
    settle_plot_auto,
)

FARM_DB_PATH = "farm.db"


def get_farm_conn(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or FARM_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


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
                codex_json TEXT NOT NULL DEFAULT '[]',
                locked_crops_json TEXT NOT NULL DEFAULT '[]',
                alarm_enabled INTEGER NOT NULL DEFAULT 0,
                sale_alarm_enabled INTEGER NOT NULL DEFAULT 0,
                alarm_channel_id TEXT,
                auto_harvest_enabled INTEGER NOT NULL DEFAULT 1,
                greenhouse_enabled INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS farm_plots (
                user_id TEXT NOT NULL,
                slot_idx INTEGER NOT NULL,
                crop_id TEXT,
                planted_at REAL,
                ready_at REAL,
                fallow_since REAL,
                fallow_bonus REAL NOT NULL DEFAULT 0.0,
                climate_mode TEXT NOT NULL DEFAULT 'none',
                fertilized INTEGER NOT NULL DEFAULT 0,
                alarm_sent INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, slot_idx)
            );

            CREATE TABLE IF NOT EXISTS farm_breeds (
                user_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                taste INTEGER NOT NULL DEFAULT 0,
                hardy INTEGER NOT NULL DEFAULT 0,
                yield_stat INTEGER NOT NULL DEFAULT 0,
                speed_stat INTEGER NOT NULL DEFAULT 0,
                seed_points INTEGER NOT NULL DEFAULT 0,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, crop_id)
            );

            CREATE TABLE IF NOT EXISTS farm_crop_lots (
                lot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 0,
                taste INTEGER NOT NULL DEFAULT 0,
                hardy INTEGER NOT NULL DEFAULT 0,
                freshness TEXT NOT NULL DEFAULT 'fresh',
                harvest_date TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS farm_inventory (
                user_id TEXT NOT NULL,
                item_type TEXT NOT NULL,
                item_id TEXT NOT NULL,
                qty INTEGER NOT NULL DEFAULT 0,
                avg_quality INTEGER NOT NULL DEFAULT 0,
                avg_hardy INTEGER NOT NULL DEFAULT 0,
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
                avg_quality INTEGER NOT NULL DEFAULT 0,
                avg_hardy INTEGER NOT NULL DEFAULT 0,
                freshness TEXT NOT NULL DEFAULT 'fresh',
                is_auto_queue INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                npc_buy_at REAL,
                npc_buyer_name TEXT,
                status TEXT NOT NULL DEFAULT 'open'
            );

            CREATE TABLE IF NOT EXISTS auction_queue (
                queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
                seller_id TEXT NOT NULL,
                crop_id TEXT NOT NULL,
                qty INTEGER NOT NULL,
                unit_price INTEGER NOT NULL,
                avg_quality INTEGER NOT NULL DEFAULT 0,
                avg_hardy INTEGER NOT NULL DEFAULT 0,
                freshness TEXT NOT NULL DEFAULT 'fresh',
                duration_seconds INTEGER NOT NULL,
                created_at REAL NOT NULL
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

            CREATE TABLE IF NOT EXISTS farm_notifications (
                notif_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at REAL NOT NULL,
                pending_push INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS farm_panel_messages (
                user_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )
        # 기존 farm.db 호환 컬럼 보강 (인덱스 생성 전에 반드시 먼저 수행)
        _ensure_column(conn, "farm_profile", "locked_crops_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "farm_profile", "alarm_enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_profile", "sale_alarm_enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_profile", "alarm_channel_id", "TEXT")
        _ensure_column(conn, "farm_profile", "auto_harvest_enabled", "INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "farm_profile", "greenhouse_enabled", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_plots", "climate_mode", "TEXT NOT NULL DEFAULT 'none'")
        _ensure_column(conn, "farm_plots", "alarm_sent", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_breeds", "speed_stat", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_breeds", "seed_points", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_breeds", "attempt_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "farm_inventory", "avg_hardy", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "auction_listings", "avg_hardy", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "auction_listings", "freshness", "TEXT NOT NULL DEFAULT 'fresh'")
        _ensure_column(conn, "auction_listings", "is_auto_queue", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "auction_listings", "npc_buy_at", "REAL")
        _ensure_column(conn, "auction_listings", "npc_buyer_name", "TEXT")
        _ensure_column(conn, "farm_notifications", "pending_push", "INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_notif_user_id "
            "ON farm_notifications (user_id, notif_id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_notif_pending "
            "ON farm_notifications (pending_push)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_plots_ready "
            "ON farm_plots (alarm_sent, ready_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auction_status_expires "
            "ON auction_listings (status, expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auction_status_npc_buy "
            "ON auction_listings (status, npc_buy_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auction_queue_seller "
            "ON auction_queue (seller_id, queue_id ASC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_panel_expires "
            "ON farm_panel_messages (expires_at)"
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
                "INSERT OR IGNORE INTO farm_plots (user_id, slot_idx, fallow_since) VALUES (?, ?, ?)",
                (uid, idx, now),
            )
        row = conn.execute("SELECT * FROM farm_profile WHERE user_id = ?", (uid,)).fetchone()

    data = dict(row)
    data["upgrades"] = json.loads(data["upgrades_json"] or "{}")
    data["tools"] = json.loads(data["tools_json"] or "[]")
    data["codex"] = json.loads(data["codex_json"] or "[]")
    data["locked_crops"] = json.loads(data.get("locked_crops_json") or "[]")
    return data


def set_locked_crops(conn: sqlite3.Connection, user_id: str, crop_ids: list[str]) -> list[str]:
    """창고 즉시 전량판매에서 제외할 잠금 작물 목록을 저장한다."""
    uid = str(user_id)
    ensure_profile(conn, uid)
    valid = [cid for cid in dict.fromkeys(str(c) for c in crop_ids) if cid in CROPS]
    conn.execute(
        "UPDATE farm_profile SET locked_crops_json = ? WHERE user_id = ?",
        (json.dumps(valid), uid),
    )
    return valid


# ── 작물별 종자 개량 & 종자 포인트 ─────────────────────────────────
def get_breed_stats(conn: sqlite3.Connection, user_id: str, crop_id: str) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT taste, hardy, yield_stat, speed_stat, seed_points, attempt_count
        FROM farm_breeds
        WHERE user_id = ? AND crop_id = ?
        """,
        (str(user_id), crop_id),
    ).fetchone()
    if row is None:
        return {
            "taste": 0,
            "hardy": 0,
            "yield_stat": 0,
            "speed_stat": 0,
            "seed_points": 0,
            "attempt_count": 0,
        }
    return {
        "taste": int(row["taste"]),
        "hardy": int(row["hardy"]),
        "yield_stat": int(row["yield_stat"]),
        "speed_stat": int(row["speed_stat"]),
        "seed_points": int(row["seed_points"]),
        "attempt_count": int(row["attempt_count"]),
    }


def add_seed_points(conn: sqlite3.Connection, user_id: str, crop_id: str, points: int) -> None:
    if points <= 0:
        return
    conn.execute(
        """
        INSERT INTO farm_breeds (user_id, crop_id, taste, hardy, yield_stat, speed_stat, seed_points, attempt_count)
        VALUES (?, ?, 0, 0, 0, 0, ?, 0)
        ON CONFLICT(user_id, crop_id) DO UPDATE SET
            seed_points = seed_points + excluded.seed_points
        """,
        (str(user_id), crop_id, int(points)),
    )


def save_breed_stats(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str,
    stats: dict[str, int],
    attempt_count: int,
    seed_points: int | None = None,
) -> None:
    sp = int(stats.get("seed_points", 0)) if seed_points is None else int(seed_points)
    conn.execute(
        """
        INSERT INTO farm_breeds (user_id, crop_id, taste, hardy, yield_stat, speed_stat, seed_points, attempt_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, crop_id) DO UPDATE SET
            taste = excluded.taste,
            hardy = excluded.hardy,
            yield_stat = excluded.yield_stat,
            speed_stat = excluded.speed_stat,
            seed_points = excluded.seed_points,
            attempt_count = excluded.attempt_count
        """,
        (
            str(user_id),
            crop_id,
            int(stats["taste"]),
            int(stats["hardy"]),
            int(stats["yield_stat"]),
            int(stats.get("speed_stat", 0)),
            max(0, sp),
            int(attempt_count),
        ),
    )


# ── 작물 로트 창고 ────────────────────────────────────────────────
def add_crop_lot(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str,
    qty: int,
    *,
    taste: int = 0,
    hardy: int = 0,
    freshness: str = "fresh",
    harvest_date: str | None = None,
) -> None:
    if qty <= 0:
        return
    uid = str(user_id)
    h_date = harvest_date or date.today().isoformat()
    fresh_val = freshness if freshness in {"fresh", "wilted", "ruined"} else "fresh"
    row = conn.execute(
        """
        SELECT lot_id FROM farm_crop_lots
        WHERE user_id = ? AND crop_id = ? AND taste = ? AND hardy = ?
          AND freshness = ? AND harvest_date = ?
        LIMIT 1
        """,
        (uid, crop_id, int(taste), int(hardy), fresh_val, h_date),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO farm_crop_lots (user_id, crop_id, qty, taste, hardy, freshness, harvest_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (uid, crop_id, int(qty), int(taste), int(hardy), fresh_val, h_date),
        )
    else:
        conn.execute(
            "UPDATE farm_crop_lots SET qty = qty + ? WHERE lot_id = ?",
            (int(qty), int(row["lot_id"])),
        )


def get_crop_lots(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str | None = None,
    *,
    include_ruined: bool = True,
) -> list[dict[str, Any]]:
    ruined_clause = "" if include_ruined else " AND freshness != 'ruined'"
    order_fresh = "CASE freshness WHEN 'fresh' THEN 0 WHEN 'wilted' THEN 1 ELSE 2 END ASC"
    if crop_id is not None:
        rows = conn.execute(
            f"""
            SELECT * FROM farm_crop_lots
            WHERE user_id = ? AND crop_id = ? AND qty > 0{ruined_clause}
            ORDER BY {order_fresh},
                     taste DESC, hardy DESC, harvest_date DESC, lot_id DESC
            """,
            (str(user_id), crop_id),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT * FROM farm_crop_lots
            WHERE user_id = ? AND qty > 0{ruined_clause}
            ORDER BY crop_id ASC,
                     {order_fresh},
                     taste DESC, hardy DESC, harvest_date DESC, lot_id DESC
            """,
            (str(user_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_crop_totals(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    include_ruined: bool = True,
) -> dict[str, int]:
    ruined_clause = "" if include_ruined else " AND freshness != 'ruined'"
    rows = conn.execute(
        f"""
        SELECT crop_id, SUM(qty) AS total_qty
        FROM farm_crop_lots
        WHERE user_id = ? AND qty > 0{ruined_clause}
        GROUP BY crop_id
        """,
        (str(user_id),),
    ).fetchall()
    return {str(r["crop_id"]): int(r["total_qty"]) for r in rows}


def consume_crop_lots(
    conn: sqlite3.Connection,
    user_id: str,
    crop_id: str,
    qty: int,
    *,
    prefer: str = "best",
    include_ruined: bool = True,
) -> tuple[int, int] | None:
    """작물 로트에서 qty개를 차감하고 가중 평균 (taste, hardy)를 반환한다. 부족하면 None."""
    if qty <= 0:
        return 0, 0
    uid = str(user_id)
    lots = get_crop_lots(conn, uid, crop_id, include_ruined=include_ruined)
    if sum(int(x["qty"]) for x in lots) < qty:
        return None

    if prefer == "worst":
        rank_map = {"ruined": 0, "wilted": 1, "fresh": 2}
        lots.sort(
            key=lambda x: (
                rank_map.get(str(x["freshness"]), 2),
                int(x["taste"]),
                int(x["hardy"]),
                str(x["harvest_date"]),
                int(x["lot_id"]),
            )
        )
    else:
        rank_map = {"fresh": 0, "wilted": 1, "ruined": 2}
        lots.sort(
            key=lambda x: (
                rank_map.get(str(x["freshness"]), 2),
                -int(x["taste"]),
                -int(x["hardy"]),
                str(x["harvest_date"]),
                int(x["lot_id"]),
            )
        )

    rem = qty
    taste_sum = 0
    hardy_sum = 0
    for lot in lots:
        if rem <= 0:
            break
        avail = int(lot["qty"])
        take = min(rem, avail)
        taste_sum += int(lot["taste"]) * take
        hardy_sum += int(lot["hardy"]) * take
        rem -= take
        if take >= avail:
            conn.execute("DELETE FROM farm_crop_lots WHERE lot_id = ?", (int(lot["lot_id"]),))
        else:
            conn.execute(
                "UPDATE farm_crop_lots SET qty = qty - ? WHERE lot_id = ?",
                (take, int(lot["lot_id"])),
            )

    return int(round(taste_sum / qty)), int(round(hardy_sum / qty))


def consume_crop_lot_by_id(
    conn: sqlite3.Connection,
    user_id: str,
    lot_id: int,
    qty: int,
) -> dict[str, Any] | None:
    """특정 lot_id에서 qty개를 차감하고 해당 로트 정보를 반환한다."""
    if qty <= 0:
        return None
    row = conn.execute(
        "SELECT * FROM farm_crop_lots WHERE lot_id = ? AND user_id = ?",
        (int(lot_id), str(user_id)),
    ).fetchone()
    if row is None or int(row["qty"]) < qty:
        return None
    rem = int(row["qty"]) - qty
    if rem <= 0:
        conn.execute("DELETE FROM farm_crop_lots WHERE lot_id = ?", (int(lot_id),))
    else:
        conn.execute("UPDATE farm_crop_lots SET qty = ? WHERE lot_id = ?", (rem, int(lot_id)))
    return dict(row)


# ── 일반 인벤토리 (완성 요리 등) ──────────────────────────────────
def add_inventory_item(
    conn: sqlite3.Connection,
    user_id: str,
    item_type: str,
    item_id: str,
    qty: int,
    *,
    quality: int = 0,
    hardy: int = 0,
    unit_value: int = 0,
    display_name: str = "",
) -> None:
    if qty <= 0:
        return
    if item_type == "crop":
        add_crop_lot(conn, user_id, item_id, qty, taste=quality, hardy=hardy)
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
    if item_type == "crop":
        return consume_crop_lots(conn, user_id, item_id, qty, prefer="best")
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
    if item_type == "crop":
        return get_crop_lots(conn, user_id)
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


# ── 플레이어별 최근 알림 로그 & 백그라운드 푸시 ────────────────────
def add_notification(
    conn: sqlite3.Connection,
    user_id: str,
    kind: str,
    message: str,
    *,
    created_at: float | None = None,
    push: bool = False,
    limit: int = NOTIFICATION_LOG_LIMIT,
) -> None:
    """유저의 최근 알림 로그에 1건을 기록하고 최신 limit건만 유지한다."""
    uid = str(user_id)
    ts = created_at if created_at is not None else time.time()
    conn.execute(
        """
        INSERT INTO farm_notifications (user_id, kind, message, created_at, pending_push)
        VALUES (?, ?, ?, ?, ?)
        """,
        (uid, kind, message, float(ts), 1 if push else 0),
    )
    conn.execute(
        """
        DELETE FROM farm_notifications
        WHERE user_id = ?
          AND notif_id NOT IN (
              SELECT notif_id FROM farm_notifications
              WHERE user_id = ?
              ORDER BY notif_id DESC
              LIMIT ?
          )
        """,
        (uid, uid, max(1, int(limit))),
    )


def get_recent_notifications(
    conn: sqlite3.Connection,
    user_id: str,
    limit: int = NOTIFICATION_LOG_LIMIT,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT notif_id, kind, message, created_at
        FROM farm_notifications
        WHERE user_id = ?
        ORDER BY notif_id DESC
        LIMIT ?
        """,
        (str(user_id), max(1, int(limit))),
    ).fetchall()
    return [dict(r) for r in rows]


def has_background_farm_work(conn: sqlite3.Connection, now_ts: float) -> bool:
    """읽기 전용 빠른 체크: 처리할 수확 완료·만료 경매·대기 푸시·만료 농장 메시지가 있을 때만 True."""
    if conn.execute(
        "SELECT 1 FROM farm_notifications WHERE pending_push = 1 LIMIT 1"
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM farm_plots WHERE crop_id IS NOT NULL AND ready_at IS NOT NULL "
        "AND ready_at <= ? AND alarm_sent = 0 LIMIT 1",
        (float(now_ts),),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM auction_listings WHERE status = 'open' "
        "AND (expires_at <= ? OR (npc_buy_at IS NOT NULL AND npc_buy_at <= ?)) LIMIT 1",
        (float(now_ts), float(now_ts)),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM farm_panel_messages WHERE expires_at <= ? LIMIT 1",
        (float(now_ts),),
    ).fetchone():
        return True
    return False


# ── 농장 패널 메시지 생명주기 (유저당 1개 · 24시간 유지 · 재시작 시 정리) ──
def replace_farm_panel_message(
    conn: sqlite3.Connection,
    user_id: str,
    channel_id: str,
    message_id: str,
    created_at: float,
    expires_at: float,
) -> tuple[str, str] | None:
    """유저의 활성 농장 메시지를 갱신하고, 교체된 이전 (channel_id, message_id)를 반환한다."""
    uid = str(user_id)
    prev = conn.execute(
        "SELECT channel_id, message_id FROM farm_panel_messages WHERE user_id = ?",
        (uid,),
    ).fetchone()
    conn.execute(
        """
        INSERT INTO farm_panel_messages (user_id, channel_id, message_id, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            channel_id = excluded.channel_id,
            message_id = excluded.message_id,
            created_at = excluded.created_at,
            expires_at = excluded.expires_at
        """,
        (uid, str(channel_id), str(message_id), float(created_at), float(expires_at)),
    )
    if prev is not None and str(prev["message_id"]) != str(message_id):
        return str(prev["channel_id"]), str(prev["message_id"])
    return None


def pop_expired_farm_panel_messages(
    conn: sqlite3.Connection,
    now_ts: float,
) -> list[tuple[str, str]]:
    """유지 시간이 만료된 농장 패널 메시지 목록을 꺼내고 DB에서 삭제한다."""
    rows = conn.execute(
        "SELECT user_id, channel_id, message_id FROM farm_panel_messages WHERE expires_at <= ?",
        (float(now_ts),),
    ).fetchall()
    if not rows:
        return []
    conn.execute(
        "DELETE FROM farm_panel_messages WHERE expires_at <= ?",
        (float(now_ts),),
    )
    return [(str(r["channel_id"]), str(r["message_id"])) for r in rows]


def pop_farm_panel_messages_before(
    conn: sqlite3.Connection,
    before_ts: float,
) -> list[tuple[str, str]]:
    """재시작/리로드 이전에 생성된 기존 농장 패널 메시지 목록을 꺼내고 DB에서 삭제한다."""
    rows = conn.execute(
        "SELECT user_id, channel_id, message_id FROM farm_panel_messages WHERE created_at < ?",
        (float(before_ts),),
    ).fetchall()
    if not rows:
        return []
    conn.execute(
        "DELETE FROM farm_panel_messages WHERE created_at < ?",
        (float(before_ts),),
    )
    return [(str(r["channel_id"]), str(r["message_id"])) for r in rows]


def pop_due_harvest_alarms(
    conn: sqlite3.Connection,
    now_ts: float,
) -> list[tuple[str, str, dict[str, int]]]:
    """다 자란 밭을 감지해 최근 알림 로그에 기록하고, 수확 알림 ON 유저만 푸시 대상 반환."""
    rows = conn.execute(
        """
        SELECT p.user_id, pr.alarm_enabled, pr.alarm_channel_id, p.slot_idx, p.crop_id
        FROM farm_plots p
        JOIN farm_profile pr ON pr.user_id = p.user_id
        WHERE p.crop_id IS NOT NULL
          AND p.ready_at IS NOT NULL
          AND p.ready_at <= ?
          AND p.alarm_sent = 0
        ORDER BY p.user_id, p.slot_idx
        """,
        (float(now_ts),),
    ).fetchall()
    if not rows:
        return []

    by_user: dict[str, dict[str, int]] = {}
    user_push_target: dict[str, str | None] = {}
    for r in rows:
        uid = str(r["user_id"])
        cid = str(r["crop_id"])
        slot_idx = int(r["slot_idx"])
        conn.execute(
            "UPDATE farm_plots SET alarm_sent = 1 WHERE user_id = ? AND slot_idx = ?",
            (uid, slot_idx),
        )
        counts = by_user.setdefault(uid, {})
        counts[cid] = counts.get(cid, 0) + 1
        if r["alarm_enabled"] and r["alarm_channel_id"] is not None:
            user_push_target[uid] = str(r["alarm_channel_id"])
        else:
            user_push_target.setdefault(uid, None)

    push_list: list[tuple[str, str, dict[str, int]]] = []
    for uid, counts in by_user.items():
        summary = ", ".join(
            f"{CROPS[cid].emoji}{CROPS[cid].name} {cnt}칸"
            for cid, cnt in counts.items()
            if cid in CROPS
        )
        if summary:
            add_notification(
                conn,
                uid,
                "harvest",
                f"🌱 작물 수확 가능! ({summary})",
                created_at=now_ts,
                push=False,
            )
        ch_id = user_push_target.get(uid)
        if ch_id is not None:
            push_list.append((uid, ch_id, counts))

    return push_list


def pop_due_sale_pushes(
    conn: sqlite3.Connection,
    now_ts: float,
) -> list[tuple[str, str, list[str]]]:
    """만료 경매를 정산하고 대기 중인 판매·유찰 푸시 알림을 꺼낸다."""
    # 만료·NPC 방문 도달 경매 전체 정산 (판매 알림 ON 유저는 pending_push=1로 적재됨)
    expired_sellers = [
        str(r["seller_id"])
        for r in conn.execute(
            "SELECT DISTINCT seller_id FROM auction_listings WHERE status = 'open' "
            "AND (expires_at <= ? OR (npc_buy_at IS NOT NULL AND npc_buy_at <= ?))",
            (float(now_ts), float(now_ts)),
        ).fetchall()
    ]
    for seller_id in expired_sellers:
        settle_expired_auctions(conn, seller_id, now_ts, push_notify=True)

    rows = conn.execute(
        """
        SELECT n.notif_id, n.user_id, n.kind, n.message,
               pr.sale_alarm_enabled, pr.alarm_channel_id
        FROM farm_notifications n
        JOIN farm_profile pr ON pr.user_id = n.user_id
        WHERE n.pending_push = 1
        ORDER BY n.notif_id ASC
        """
    ).fetchall()
    if not rows:
        return []

    grouped: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        conn.execute(
            "UPDATE farm_notifications SET pending_push = 0 WHERE notif_id = ?",
            (int(r["notif_id"]),),
        )
        if r["sale_alarm_enabled"] and r["alarm_channel_id"] is not None:
            key = (str(r["user_id"]), str(r["alarm_channel_id"]))
            grouped.setdefault(key, []).append(str(r["message"]))

    return [(uid, ch_id, msgs) for (uid, ch_id), msgs in grouped.items()]


def craft_fertilizer_from_ruined(conn: sqlite3.Connection, user_id: str) -> tuple[bool, str]:
    """망한 작물(freshness='ruined')만 3개 소비해 만능 비료 1개를 제작한다."""
    uid = str(user_id)
    ensure_profile(conn, uid)
    rows = conn.execute(
        """
        SELECT * FROM farm_crop_lots
        WHERE user_id = ? AND freshness = 'ruined' AND qty > 0
        ORDER BY harvest_date ASC, lot_id ASC
        """,
        (uid,),
    ).fetchall()
    totals: dict[str, int] = defaultdict(int)
    for r in rows:
        cid = str(r["crop_id"])
        if cid in CROPS:
            totals[cid] += int(r["qty"])
    eligible = [cid for cid, q in totals.items() if q >= FERTILIZER_CROP_COST]
    if not eligible:
        return False, f"동일한 **망한 작물** {FERTILIZER_CROP_COST}개 이상이 필요합니다. (신선·시든 작물은 제작 불가)"

    # 가장 저렴한 작물 우선으로 분쇄
    target_cid = min(eligible, key=lambda c: (CROPS[c].base_price, c))
    rem = FERTILIZER_CROP_COST
    for r in rows:
        if rem <= 0:
            break
        if str(r["crop_id"]) != target_cid:
            continue
        avail = int(r["qty"])
        take = min(rem, avail)
        rem -= take
        if take >= avail:
            conn.execute("DELETE FROM farm_crop_lots WHERE lot_id = ?", (int(r["lot_id"]),))
        else:
            conn.execute(
                "UPDATE farm_crop_lots SET qty = qty - ? WHERE lot_id = ?",
                (take, int(r["lot_id"])),
            )
    conn.execute(
        "UPDATE farm_profile SET fertilizer = fertilizer + 1 WHERE user_id = ?",
        (uid,),
    )
    return True, f"🧪 망한 {CROPS[target_cid].emoji}{CROPS[target_cid].name} {FERTILIZER_CROP_COST}개를 갈아 **만능 비료 1개** 제작!"


# ── 경매장 · 자동 순차 판매 대기열 · 자동 농사 지연 정산 ──────────
def get_auction_queue(conn: sqlite3.Connection, seller_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM auction_queue WHERE seller_id = ? ORDER BY queue_id ASC",
        (str(seller_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def _has_korean_batchim(text: str) -> bool:
    for ch in reversed(text.strip()):
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            return (code - 0xAC00) % 28 != 0
    return False


def _format_npc_purchase_message(
    listing_id: int,
    crop_id: str,
    qty: int,
    payout: int,
    npc_name: str | None,
    *,
    is_auto_queue: bool,
    is_instant: bool = False,
    promoted: int = 0,
) -> str:
    crop = CROPS[crop_id]
    mode_tag = "자동판매 " if is_auto_queue else "경매 "
    action_txt = "정가 즉시 매입" if is_instant else "정가 매입"
    promo_txt = f" · 대기열 {promoted}건 자동 출품" if promoted > 0 else ""
    name = str(npc_name or "NPC")
    josa = "이" if _has_korean_batchim(name) else "가"
    return (
        f"📚 **{name}**{josa} {mode_tag}#{listing_id} "
        f"{crop.emoji}{crop.name}×{qty} {action_txt}! (+{payout:,}G{promo_txt})"
    )


def promote_auction_queue(
    conn: sqlite3.Connection,
    seller_id: str,
    *,
    now_ts: float | None = None,
    limit: int | None = None,
    rng: random.Random | None = None,
) -> int:
    """빈 경매 슬롯이 있는 만큼 경매 대기열에서 자동으로 출품한다."""
    uid = str(seller_id)
    now = now_ts if now_ts is not None else time.time()
    profile = ensure_profile(conn, uid, now)
    max_slots = auction_slot_capacity(int(profile["upgrades"].get("auction_slots", 0)))
    open_cnt = int(
        conn.execute(
            "SELECT COUNT(*) AS cnt FROM auction_listings WHERE seller_id = ? AND status = 'open'",
            (uid,),
        ).fetchone()["cnt"]
    )
    free_slots = max(0, max_slots - open_cnt)
    if limit is not None:
        free_slots = min(free_slots, max(0, int(limit)))
    if free_slots <= 0:
        return 0

    queued = conn.execute(
        "SELECT * FROM auction_queue WHERE seller_id = ? ORDER BY queue_id ASC LIMIT ?",
        (uid, free_slots),
    ).fetchall()
    if not queued:
        return 0

    promoted = 0
    for qrow in queued:
        dur = max(1, int(qrow["duration_seconds"]))
        freshness = str(qrow["freshness"] or "fresh")
        npc_buy_at, npc_buyer_name = roll_npc_auction_visit(
            is_auto_queue=True,
            freshness=freshness,
            created_at=float(now),
            duration_seconds=float(dur),
            rng=rng,
        )
        conn.execute(
            """
            INSERT INTO auction_listings
                (seller_id, crop_id, qty, unit_price, avg_quality, avg_hardy,
                 freshness, is_auto_queue, created_at, expires_at,
                 npc_buy_at, npc_buyer_name, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 'open')
            """,
            (
                uid,
                str(qrow["crop_id"]),
                int(qrow["qty"]),
                int(qrow["unit_price"]),
                int(qrow["avg_quality"]),
                int(qrow["avg_hardy"]),
                freshness,
                float(now),
                float(now) + dur,
                npc_buy_at,
                npc_buyer_name,
            ),
        )
        conn.execute("DELETE FROM auction_queue WHERE queue_id = ?", (int(qrow["queue_id"]),))
        promoted += 1
    return promoted


def settle_expired_auctions(
    conn: sqlite3.Connection,
    seller_id: str,
    now_ts: float,
    *,
    push_notify: bool = False,
    rng: random.Random | None = None,
) -> list[str]:
    """만료되거나 고전 NPC가 방문한 경매 출품을 시간순으로 정산하고, 빈 슬롯에 대기열을 순차 자동 출품한다."""
    uid = str(seller_id)
    logs: list[str] = []
    seller_prof = ensure_profile(conn, uid, now_ts)
    want_push = push_notify and bool(seller_prof.get("sale_alarm_enabled", 0))

    # 방치/오프라인 동안 여러 웨이브가 연속 만료·NPC 방문된 경우까지 시간순으로 정확히 정산
    for _ in range(500):
        rows = conn.execute(
            """
            SELECT *,
                   CASE
                       WHEN npc_buy_at IS NOT NULL AND npc_buy_at < expires_at THEN npc_buy_at
                       ELSE expires_at
                   END AS settle_at
            FROM auction_listings
            WHERE seller_id = ? AND status = 'open'
              AND (expires_at <= ? OR (npc_buy_at IS NOT NULL AND npc_buy_at <= ?))
            ORDER BY settle_at ASC, listing_id ASC
            """,
            (uid, float(now_ts), float(now_ts)),
        ).fetchall()
        if not rows:
            break

        for row in rows:
            cid = str(row["crop_id"])
            qty = int(row["qty"])
            hardy = int(row["avg_hardy"])
            freshness = str(row["freshness"] or "fresh")
            is_auto_q = bool(row["is_auto_queue"])
            npc_buy_at = row["npc_buy_at"]

            if (
                npc_buy_at is not None
                and float(npc_buy_at) <= float(now_ts)
                and freshness != "ruined"
            ):
                settle_ts = min(float(row["expires_at"]), float(npc_buy_at))
                payout = calc_npc_buyer_payout(cid, qty, freshness)
                conn.execute(
                    "UPDATE auction_listings SET status = 'npc_bought' WHERE listing_id = ?",
                    (int(row["listing_id"]),),
                )
                conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (payout, uid))
                msg = _format_npc_purchase_message(
                    int(row["listing_id"]),
                    cid,
                    qty,
                    payout,
                    row["npc_buyer_name"],
                    is_auto_queue=is_auto_q,
                )
                logs.append(msg)
                add_notification(
                    conn,
                    uid,
                    "npc_sale",
                    msg,
                    created_at=settle_ts,
                    push=want_push,
                )
                promote_auction_queue(conn, uid, now_ts=settle_ts, limit=1, rng=rng)
                continue

            rate = calc_auction_unsold_rate(hardy)
            payout = calc_auction_unsold_payout(cid, qty, hardy, freshness)
            conn.execute(
                "UPDATE auction_listings SET status = 'expired_npc' WHERE listing_id = ?",
                (int(row["listing_id"]),),
            )
            conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (payout, uid))
            pct = int(round(rate * 100))
            if is_auto_q:
                msg = (
                    f"🔄 자동판매 #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
                    f"정산 완료 (+{payout:,}G · 보호율 {pct}%)"
                )
            else:
                msg = (
                    f"🏛️ 경매 #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
                    f"유찰 정산 (+{payout:,}G · 강인함 보호 {pct}%)"
                )
            logs.append(msg)
            add_notification(
                conn,
                uid,
                "auction_expired",
                msg,
                created_at=float(row["expires_at"]),
                push=want_push,
            )
            # 슬롯이 빈 시점(expires_at) 기준으로 즉시 다음 대기열 1건 승격
            promote_auction_queue(conn, uid, now_ts=float(row["expires_at"]), limit=1, rng=rng)

    # 남은 빈 슬롯이 있다면 현재 시각 기준으로 대기열 보충
    promote_auction_queue(conn, uid, now_ts=float(now_ts), rng=rng)
    return logs


def enqueue_warehouse_auto_sale(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    now_ts: float | None = None,
    rng: random.Random | None = None,
) -> tuple[int, int, int, str]:
    """잠금되지 않은 창고 작물을 묶음 크기 단위로 분할해 경매 대기열에 일괄 등록하고 빈 슬롯에 자동 출품한다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    settle_expired_auctions(conn, uid, now, rng=rng)
    profile = ensure_profile(conn, uid, now)
    locked = set(profile.get("locked_crops", []))
    bundle_cap = auction_bundle_capacity(int(profile["upgrades"].get("bundle_size", 0)))
    lots = get_crop_lots(conn, uid, include_ruined=True)
    if not lots:
        return 0, 0, 0, "자동 판매 대기열에 올릴 작물이 창고에 없습니다."

    queued_lot_ids: list[int] = []
    skipped_crops: set[str] = set()
    total_qty = 0
    total_bundles = 0
    total_est_gold = 0
    max_bundle_dur = 0

    for lot in lots:
        cid = str(lot["crop_id"])
        if cid not in CROPS:
            continue
        if cid in locked:
            skipped_crops.add(cid)
            continue
        qty = int(lot["qty"])
        if qty <= 0:
            continue
        taste = int(lot["taste"])
        hardy = int(lot["hardy"])
        freshness = str(lot["freshness"] or "fresh")
        unit_price = calc_crop_listing_unit_price(cid, freshness)

        rem = qty
        while rem > 0:
            chunk = min(rem, bundle_cap)
            rem -= chunk
            est_payout = calc_auction_unsold_payout(cid, chunk, hardy, freshness)
            dur = calc_auto_sale_duration_seconds(cid, chunk, hardy, freshness)
            conn.execute(
                """
                INSERT INTO auction_queue
                    (seller_id, crop_id, qty, unit_price, avg_quality, avg_hardy,
                     freshness, duration_seconds, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (uid, cid, chunk, unit_price, taste, hardy, freshness, dur, float(now)),
            )
            total_bundles += 1
            total_est_gold += est_payout
            max_bundle_dur = max(max_bundle_dur, dur)

        queued_lot_ids.append(int(lot["lot_id"]))
        total_qty += qty

    if total_qty <= 0:
        if skipped_crops:
            return 0, 0, 0, "보유한 작물이 모두 판매 잠금 상태입니다. (🔒 작물 판매잠금에서 해제 가능)"
        return 0, 0, 0, "자동 판매 대기열에 올릴 작물이 창고에 없습니다."

    for lid in queued_lot_ids:
        conn.execute("DELETE FROM farm_crop_lots WHERE lot_id = ?", (lid,))

    promoted_now = promote_auction_queue(conn, uid, now_ts=now, rng=rng)
    remaining_q = max(0, total_bundles - promoted_now)
    skip_txt = f" (🔒잠금 {len(skipped_crops)}종 제외)" if skipped_crops else ""
    msg = (
        f"📦 창고 작물 {total_qty:,}개({total_bundles}묶음 · 예상 정산 `{total_est_gold:,}G`) 자동판매 등록!"
        f"\n즉시 출품 `{promoted_now}건` · 대기열 `{remaining_q}건` (최대 소요 `{format_duration(max_bundle_dur)}`){skip_txt}"
    )
    add_notification(conn, uid, "sale", msg, created_at=now, push=False)
    return total_qty, total_bundles, promoted_now, msg


def cancel_auction_queue(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    now_ts: float | None = None,
) -> tuple[int, int, str]:
    """아직 경매장에 올라가지 않은 대기열 작물을 모두 창고로 회수한다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    ensure_profile(conn, uid, now)
    rows = conn.execute(
        "SELECT * FROM auction_queue WHERE seller_id = ? ORDER BY queue_id ASC",
        (uid,),
    ).fetchall()
    if not rows:
        return 0, 0, "취소할 경매 대기열 물품이 없습니다."

    today_str = date.fromtimestamp(now).isoformat()
    total_qty = 0
    for r in rows:
        cid = str(r["crop_id"])
        qty = int(r["qty"])
        if cid in CROPS and qty > 0:
            add_crop_lot(
                conn,
                uid,
                cid,
                qty,
                taste=int(r["avg_quality"]),
                hardy=int(r["avg_hardy"]),
                freshness=str(r["freshness"] or "fresh"),
                harvest_date=today_str,
            )
            total_qty += qty
    conn.execute("DELETE FROM auction_queue WHERE seller_id = ?", (uid,))
    msg = f"↩️ 경매 대기열 {len(rows)}묶음(총 {total_qty:,}개)을 창고로 회수했습니다."
    return len(rows), total_qty, msg


def settle_auction_listing_instant(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    listing_id: int | None = None,
    now_ts: float | None = None,
    rng: random.Random | None = None,
) -> tuple[bool, str]:
    """출품 중인 경매 매물 1건을 즉시 정산하고 빈 슬롯에 대기열을 승격한다.

    고전 NPC 방문이 예정된 매물(신선·시듦)은 즉시 NPC 정가 매입으로 정산된다.
    """
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    ensure_profile(conn, uid, now)
    if listing_id is not None:
        row = conn.execute(
            "SELECT * FROM auction_listings WHERE listing_id = ? AND seller_id = ? AND status = 'open'",
            (int(listing_id), uid),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM auction_listings WHERE seller_id = ? AND status = 'open' ORDER BY listing_id ASC LIMIT 1",
            (uid,),
        ).fetchone()
    if row is None:
        return False, "즉시 정산할 진행 중인 경매 매물이 없습니다."

    cid = str(row["crop_id"])
    qty = int(row["qty"])
    hardy = int(row["avg_hardy"])
    freshness = str(row["freshness"] or "fresh")
    is_auto_q = bool(row["is_auto_queue"])

    if row["npc_buy_at"] is not None and freshness != "ruined":
        payout = calc_npc_buyer_payout(cid, qty, freshness)
        conn.execute(
            "UPDATE auction_listings SET status = 'npc_bought' WHERE listing_id = ?",
            (int(row["listing_id"]),),
        )
        conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (payout, uid))
        promoted = promote_auction_queue(conn, uid, now_ts=now, rng=rng)
        msg = _format_npc_purchase_message(
            int(row["listing_id"]),
            cid,
            qty,
            payout,
            row["npc_buyer_name"],
            is_auto_queue=is_auto_q,
            is_instant=True,
            promoted=promoted,
        )
        add_notification(conn, uid, "npc_sale", msg, created_at=now, push=False)
        return True, msg

    rate = calc_auction_unsold_rate(hardy)
    payout = calc_auction_unsold_payout(cid, qty, hardy, freshness)
    conn.execute(
        "UPDATE auction_listings SET status = 'instant_sold' WHERE listing_id = ?",
        (int(row["listing_id"]),),
    )
    conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (payout, uid))
    promoted = promote_auction_queue(conn, uid, now_ts=now, rng=rng)
    pct = int(round(rate * 100))
    promo_txt = f" · 대기열 {promoted}건 자동 출품" if promoted > 0 else ""
    msg = (
        f"🏛️ 경매 #{row['listing_id']} {CROPS[cid].emoji}{CROPS[cid].name}×{qty} "
        f"즉시 정산 완료! (+{payout:,}G · 보호율 {pct}%{promo_txt})"
    )
    add_notification(conn, uid, "sale", msg, created_at=now, push=False)
    return True, msg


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

    profile = ensure_profile(conn, uid, now)
    upgrades: dict[str, int] = profile["upgrades"]
    gold = int(profile["gold"])
    fert = int(profile["fertilizer"])
    streak = int(profile["auto_delivery_streak"])
    auto_enabled = bool(profile.get("auto_harvest_enabled", 1))
    gh_enabled = bool(profile.get("greenhouse_enabled", 0))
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
    auto_seed_pts: dict[str, int] = defaultdict(int)
    for r in rows:
        if r["crop_id"] is None or r["ready_at"] is None:
            continue
        cid_s = str(r["crop_id"])
        breed = get_breed_stats(conn, uid, cid_s)
        summary = settle_plot_auto(
            crop_id=cid_s,
            planted_at=float(r["planted_at"]) if r["planted_at"] is not None else None,
            ready_at=float(r["ready_at"]),
            climate_mode=str(r["climate_mode"] or "none"),
            breed_stats=breed,
            upgrades=upgrades,
            auto_harvest_enabled=auto_enabled,
            greenhouse_enabled=gh_enabled,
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
            if summary.seed_points_gained > 0:
                add_seed_points(conn, uid, cid_s, summary.seed_points_gained)
                auto_seed_pts[cid_s] += summary.seed_points_gained
            for (cid, freshness), (qty, avg_q, avg_h) in summary.crops_harvested.items():
                add_crop_lot(
                    conn,
                    uid,
                    cid,
                    qty,
                    taste=avg_q,
                    hardy=avg_h,
                    freshness=freshness,
                    harvest_date=day.isoformat(),
                )
            conn.execute(
                """
                UPDATE farm_plots
                SET crop_id = ?, planted_at = ?, ready_at = ?, fallow_since = ?,
                    fallow_bonus = ?, climate_mode = ?, fertilized = 0, alarm_sent = 0
                WHERE user_id = ? AND slot_idx = ?
                """,
                (
                    summary.new_crop_id,
                    summary.new_planted_at,
                    summary.new_ready_at,
                    summary.new_fallow_since,
                    summary.new_fallow_bonus,
                    summary.new_climate_mode,
                    uid,
                    int(r["slot_idx"]),
                ),
            )

    if auto_occurred:
        sign = "+" if auto_gold_total >= 0 else ""
        pts_txt = ""
        if auto_seed_pts:
            pts_parts = ", ".join(f"{CROPS[c].emoji}+{p}P" for c, p in auto_seed_pts.items() if c in CROPS)
            pts_txt = f" · 종자P {pts_parts}"
        logs.append(f"🤖 자동 농사 총 {auto_count_total}회 정산 ({sign}{auto_gold_total:,}G{pts_txt})")
        today_str = day.isoformat()
        if profile.get("last_auto_delivery_date") != today_str and upgrades.get("auto_delivery", 0) > 0:
            streak += 1
            conn.execute(
                "UPDATE farm_profile SET gold = ?, fertilizer = ?, auto_delivery_streak = ?, "
                "last_auto_delivery_date = ? WHERE user_id = ?",
                (max(0, gold), fert, streak, today_str, uid),
            )
        else:
            conn.execute(
                "UPDATE farm_profile SET gold = ?, fertilizer = ? WHERE user_id = ?",
                (max(0, gold), fert, uid),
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
        add_crop_lot(
            conn,
            uid,
            cid,
            qty,
            taste=0,
            hardy=0,
            freshness="fresh",
            harvest_date=day.isoformat(),
        )
        npc_msg = f"🚚 NPC 상단에서 {CROPS[cid].emoji} {CROPS[cid].name} ×{qty} 조달 완료!"
        logs.append(npc_msg)
        add_notification(conn, uid, "npc_order", npc_msg, created_at=now, push=False)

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
    today: date | None = None,
) -> tuple[int, str]:
    """빈 밭에 최대 count칸까지 선택한 작물을 일괄/절반/1칸 심는다."""
    uid = str(user_id)
    now = now_ts if now_ts is not None else time.time()
    plant_day = today or date.fromtimestamp(now)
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

    breed = get_breed_stats(conn, uid, crop_id)
    grow_sec = calc_effective_grow_seconds(crop_id, profile["upgrades"], breed_stats=breed)
    gh_active = int(profile["upgrades"].get("greenhouse", 0)) > 0 and bool(profile.get("greenhouse_enabled", 0))
    weather = get_daily_weather(plant_day)
    climate_mode = resolve_planting_climate_mode(crop_id, weather=weather, greenhouse_active=gh_active)
    total_cost = target_n * crop.seed_cost
    max_fallow = 0.0

    for p in empty_plots[:target_n]:
        fallow_sec = (now - float(p["fallow_since"])) if p["fallow_since"] is not None else 0.0
        f_bonus = calc_fallow_bonus(fallow_sec, is_manual=True)
        max_fallow = max(max_fallow, f_bonus)
        conn.execute(
            """
            UPDATE farm_plots
            SET crop_id = ?, planted_at = ?, ready_at = ?, fallow_since = NULL,
                fallow_bonus = ?, climate_mode = ?, fertilized = 0, alarm_sent = 0
            WHERE user_id = ? AND slot_idx = ?
            """,
            (crop_id, now, now + grow_sec, f_bonus, climate_mode, uid, int(p["slot_idx"])),
        )

    if total_cost > 0:
        conn.execute("UPDATE farm_profile SET gold = gold - ? WHERE user_id = ?", (total_cost, uid))
    cost_txt = f"(-{total_cost:,}G)" if total_cost > 0 else "(무료)"
    fallow_txt = f" · 최대 휴작 +{int(round(max_fallow * 100))}%" if max_fallow >= 0.01 else ""
    if climate_mode == "greenhouse":
        climate_txt = " · 🏡비닐하우스 적용"
    elif climate_mode == "weather":
        climate_txt = f" · {weather.emoji}날씨 보너스 적용"
    else:
        climate_txt = ""
    return target_n, f"🌱 {crop.emoji} **{crop.name}** `{target_n}칸` 심기 완료! {cost_txt}{climate_txt}{fallow_txt}"


def create_auction_listing(
    conn: sqlite3.Connection,
    seller_id: str,
    crop_id: str,
    qty: int,
    unit_price: int,
    *,
    lot_id: int | None = None,
    now_ts: float | None = None,
    rng: random.Random | None = None,
) -> tuple[bool, str]:
    """농작물 묶음을 24시간 경매장에 출품한다."""
    uid = str(seller_id)
    now = now_ts if now_ts is not None else time.time()
    if qty <= 0 or unit_price <= 0:
        return False, "수량과 단가는 1 이상이어야 합니다."

    settle_expired_auctions(conn, uid, now, rng=rng)
    profile = ensure_profile(conn, uid, now)
    max_slots = auction_slot_capacity(int(profile["upgrades"].get("auction_slots", 0)))
    open_cnt = int(
        conn.execute(
            "SELECT COUNT(*) AS cnt FROM auction_listings "
            "WHERE seller_id = ? AND status = 'open' AND expires_at > ? "
            "AND (npc_buy_at IS NULL OR npc_buy_at > ?)",
            (uid, now, now),
        ).fetchone()["cnt"]
    )
    if open_cnt >= max_slots:
        return (
            False,
            f"경매장 동시 등록 한도(`{open_cnt}/{max_slots}건`)에 도달했습니다. "
            "농사상점에서 **[경매 슬롯 확장]**을 업그레이드하세요!",
        )

    if lot_id is not None:
        lot = consume_crop_lot_by_id(conn, uid, lot_id, qty)
        if lot is None or str(lot["crop_id"]) != crop_id:
            return False, f"선택한 {CROPS[crop_id].name} 로트의 보유 수량이 부족합니다."
        avg_q = int(lot["taste"])
        avg_h = int(lot["hardy"])
        freshness = str(lot["freshness"] or "fresh")
    else:
        consumed = consume_crop_lots(conn, uid, crop_id, qty, prefer="best")
        if consumed is None:
            return False, f"{CROPS[crop_id].name} 보유 수량이 부족합니다."
        avg_q, avg_h = consumed
        freshness = "fresh"

    npc_buy_at, npc_buyer_name = roll_npc_auction_visit(
        is_auto_queue=False,
        freshness=freshness,
        created_at=float(now),
        duration_seconds=float(AUCTION_DURATION_SECONDS),
        rng=rng,
    )

    conn.execute(
        """
        INSERT INTO auction_listings
            (seller_id, crop_id, qty, unit_price, avg_quality, avg_hardy,
             freshness, is_auto_queue, created_at, expires_at,
             npc_buy_at, npc_buyer_name, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'open')
        """,
        (
            uid,
            crop_id,
            qty,
            unit_price,
            avg_q,
            avg_h,
            freshness,
            now,
            now + AUCTION_DURATION_SECONDS,
            npc_buy_at,
            npc_buyer_name,
        ),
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
    allow_ruined: bool = False,
) -> tuple[int, int, str]:
    """경매장에서 저렴한 유저 매물부터 최대 qty개 구매한다. 반환: (구매 수량, 지불 골드, 메시지)."""
    uid = str(buyer_id)
    now = now_ts if now_ts is not None else time.time()
    today_str = date.today().isoformat()
    profile = ensure_profile(conn, uid, now)
    gold = int(profile["gold"])

    ruined_clause = "" if allow_ruined else " AND freshness != 'ruined'"
    listings = conn.execute(
        f"""
        SELECT * FROM auction_listings
        WHERE crop_id = ? AND status = 'open' AND expires_at > ?
          AND (npc_buy_at IS NULL OR npc_buy_at > ?)
          AND seller_id != ?{ruined_clause}
        ORDER BY unit_price ASC, listing_id ASC
        """,
        (crop_id, now, now, uid),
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

        seller_uid = str(row["seller_id"])
        listing_finished = take >= avail
        if listing_finished:
            conn.execute(
                "UPDATE auction_listings SET qty = 0, status = 'sold' WHERE listing_id = ?",
                (row["listing_id"],),
            )
        else:
            conn.execute("UPDATE auction_listings SET qty = qty - ? WHERE listing_id = ?", (take, row["listing_id"]))

        seller_prof = ensure_profile(conn, seller_uid, now)
        conn.execute("UPDATE farm_profile SET gold = gold + ? WHERE user_id = ?", (cost, seller_uid))
        if listing_finished:
            promote_auction_queue(conn, seller_uid, now_ts=now)
        sale_msg = (
            f"💰 경매 #{row['listing_id']} {CROPS[crop_id].emoji}{CROPS[crop_id].name}×{take} "
            f"판매 완료! (+{cost:,}G · 개당 {uprice:,}G)"
        )
        add_notification(
            conn,
            seller_uid,
            "sale",
            sale_msg,
            created_at=now,
            push=bool(seller_prof.get("sale_alarm_enabled", 0)),
        )
        add_crop_lot(
            conn,
            uid,
            crop_id,
            take,
            taste=int(row["avg_quality"]),
            hardy=int(row["avg_hardy"]),
            freshness=str(row["freshness"] or "fresh"),
            harvest_date=today_str,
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
        add_crop_lot(
            conn,
            uid,
            crop_id,
            qty,
            taste=0,
            hardy=0,
            freshness="fresh",
            harvest_date=date.today().isoformat(),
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
