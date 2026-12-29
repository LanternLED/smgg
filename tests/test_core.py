"""핵심 순수 로직 단위 테스트 (DB/Discord 네트워크 불필요)."""

import asyncio
import random
import sqlite3
from datetime import datetime, timedelta

import daily_claim
import mahjong_engine
import session_manager
import slot_assets
import slot_engine
import utils
from cogs import quiz, typing_game


# ── utils ───────────────────────────────────────────────────────
def test_booster_and_level_up():
    state = {"chips": 0, "booster": 1000, "exp": 0, "level": 0}
    bonus = utils.apply_game_reward(state, 100, exp_rate=0.5)
    assert bonus > 0
    assert state["chips"] == 100 + bonus
    assert state["booster"] == 1000 - bonus
    assert state["exp"] > 0


def test_calculate_score_decay_and_recovery():
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    four_hours_ago = (now - timedelta(hours=4)).isoformat()

    positive = {"active": 1, "score": 10, "last_update": four_hours_ago}
    utils.calculate_score(positive)
    assert positive["score"] == 8  # +점수는 2시간당 1 감소

    negative = {"active": 1, "score": -10, "last_update": four_hours_ago}
    utils.calculate_score(negative)
    assert negative["score"] == -6  # -점수는 1시간당 1 회복


def test_update_user_transaction_and_negative_chips_allowed(tmp_path, monkeypatch):
    db_file = tmp_path / "test_scores.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE user ("
        "user_id TEXT PRIMARY KEY, score INTEGER DEFAULT 0, last_update TEXT, "
        "active INTEGER DEFAULT 1, chips INTEGER DEFAULT 0, exp INTEGER DEFAULT 0, "
        "level INTEGER DEFAULT 0, daily_update TEXT, booster INTEGER DEFAULT 0, "
        "quiz_streak INTEGER DEFAULT 0, typing INTEGER DEFAULT 0, slot_ticket INTEGER DEFAULT 0)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(utils, "DB_PATH", str(db_file))
    monkeypatch.setattr(utils, "_slot_ticket_column_ready", False)

    async def scenario():
        state, _ = await utils.update_user("u1", lambda s: s.__setitem__("chips", -500))
        assert state["chips"] == -500
        reloaded = await utils.async_load_scores("u1")
        assert reloaded["chips"] == -500

    asyncio.run(scenario())


# ── slot_engine & slot_assets ───────────────────────────────────
def test_slot_engine_poison_burst():
    engine = slot_engine.SlotEngine(rows=3, cols=5)
    engine.board = [
        [slot_engine.SlotCell("poison") for _ in range(5)],
        [slot_engine.SlotCell("cake") for _ in range(5)],
        [slot_engine.SlotCell("apple") for _ in range(5)],
    ]
    engine.base_board = engine.board
    engine.trigger_golden(collect_frames=False)
    reward, details = engine.calculate_reward()
    assert reward == 0
    assert any("독!감!자!" in d for d in details)


def test_slot_engine_matches_simulator_equivalence():
    """실제 SlotEngine과 고속 EV 시뮬레이터가 동일 시드에서 동일한 결과를 내는지 검증."""
    for seed in range(50):
        random.seed(seed)
        engine = slot_engine.SlotEngine(rows=3, cols=5)
        engine.generate_board(preserve_snapshot=False)
        engine.trigger_golden(collect_frames=False)
        engine_reward, _ = engine.calculate_reward()

        random.seed(seed)
        sim_reward, _ = slot_engine._simulate_spin_reward(3, 5, slot_engine.MULTIPLIERS)
        assert engine_reward == sim_reward


def test_slot_assets_consistency():
    for symbol in slot_engine.SYMBOL_WEIGHTS:
        assert symbol in slot_assets.ROLL_ICONS
        assert symbol in slot_assets.STATIC_ICONS
        assert symbol in slot_assets.WINNING_ICONS
        assert symbol in slot_assets.STOP_ICONS
    for fruit in slot_engine.FRUITS:
        assert fruit in slot_assets.GOLDEN_EMOJIS
        assert fruit in slot_assets.GOLDEN_ICON


def test_daily_claim_prize_and_cap():
    assert daily_claim.calculate_prize(["cake", "cake", "cake"]) == 1000
    assert daily_claim.ticket_reward(1000, automatic=True) == daily_claim.TICKET_MAX_REWARD
    assert daily_claim.ticket_reward(1777, automatic=False) > daily_claim.TICKET_MAX_REWARD


# ── mahjong_engine ──────────────────────────────────────────────
def test_mahjong_yakuman_kokushi_13():
    hand14 = ["1m", "9m", "1p", "9p", "1s", "9s", "1z", "2z", "3z", "4z", "5z", "6z", "7z", "1m"]
    result = mahjong_engine.judge_all(
        hand14=hand14,
        kans=[],
        tsumo_tile="1m",
        riichi=False,
        double_riichi=False,
        ippatsu=False,
        rinshan_win=False,
        is_first_draw=False,
        is_last_draw=False,
        doras=[],
        ura_doras=[],
    )
    assert result["result_type"] == "yakuman"
    assert result["reward_eligible"] is True
    assert result["total_multiplier"] == 2
    assert ("국사무쌍 13면", 2) in result["yakuman"]


def test_mahjong_normal_win_not_reward_eligible():
    hand14 = ["2s", "3s", "4s", "3s", "4s", "5s", "5s", "6s", "7s", "6s", "7s", "8s", "2s", "2s"]
    result = mahjong_engine.judge_all(
        hand14=hand14,
        kans=[],
        tsumo_tile="4s",
        riichi=False,
        double_riichi=False,
        ippatsu=False,
        rinshan_win=False,
        is_first_draw=False,
        is_last_draw=False,
        doras=[],
        ura_doras=[],
    )
    assert result["result_type"] == "normal"
    assert result["reward_eligible"] is False


# ── typing_game & quiz & session_manager ────────────────────────
def test_typing_edit_distance_and_period_tolerance():
    assert typing_game.typing_edit_distance("안녕", "안녕") == 0
    assert typing_game.typing_edit_distance_with_period_tolerance("안녕하세요.", "안녕하세요") == 0
    assert typing_game.typing_edit_distance("가나", "나가") >= 1


def test_quiz_reward_progression():
    assert quiz.calculate_quiz_reward(1) == 1
    assert quiz.calculate_quiz_reward(2) > quiz.calculate_quiz_reward(1)
    assert quiz.get_stage_index(1000) == len(quiz.QUIZ_STAGES) - 1


def test_session_manager_escape_lifecycle():
    mgr = session_manager.SessionManager()
    assert not mgr.has_active("u1")
    ev = mgr.start("u1", group="typing", escapable=True)
    assert ev is not None
    assert mgr.has_active("u1")
    assert mgr.request_escape("u1") is True
    assert ev.is_set()
    assert mgr.request_escape("u1") is False  # 이미 set됨
    mgr.finish("u1", group="typing", event=ev)
    assert not mgr.has_active("u1")
