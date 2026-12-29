import asyncio
import logging
import random
import re
import sqlite3

import discord
from discord.ext import commands

from daily_claim import send_daily_notice
from session_manager import text_sessions
from utils import (
    apply_game_reward,
    async_check_level,
    async_grant_daily_booster,
    format_chip_balance,
    level_reward_bonus,
    refresh_scores,
    update_user,
)

QUIZ_DB_PATH = "dictionary.db"
QUIZ_TIMEOUT_SECONDS = 60
user_quiz_sessions: dict[str, "QuizView"] = {}
infinite_quiz_escape_events: dict[str, asyncio.Event] = {}
logger = logging.getLogger(__name__)

# (단어 선택지 수, OX 여부, 카테고리 수렴, '정답 없음' 버튼)
QUIZ_STAGES = (
    (2, False, False, False),
    (2, False, True, False),
    (3, False, False, False),
    (2, True, False, False),
    (3, False, True, False),
    (4, False, False, False),
    (2, True, True, False),
    (4, False, True, False),
    (5, False, False, False),
    (5, False, True, False),
    (5, False, False, True),
    (5, False, True, True),
)
QUESTIONS_PER_STAGE = 5
RETRY_START_STAGE = 7  # 두 번째 OX 다음 단계(8번째, 0부터 세면 7)
RETRY_MIN_REWARD = 50


def get_stage_index(streak):
    """streak: 지금까지 연속으로 맞힌 문제 수. 마지막 단계는 계속 유지된다."""
    return min(streak // QUESTIONS_PER_STAGE, len(QUIZ_STAGES) - 1)


def calculate_quiz_reward(streak):
    """streak번째 연속 정답의 보상. 1에서 시작해 문제마다 (6 - 선택지 수)씩 증가."""
    reward = 1
    for solved in range(1, streak):
        reward += 6 - QUIZ_STAGES[get_stage_index(solved)][0]
    return reward


def format_question(definition, ox_word=None):
    if ox_word is None:
        return f"'{definition}'의 뜻을 가진 단어는?"
    return f"'{definition}'의 뜻을 가진 단어는 **{ox_word}**이다. (O/X)"


def get_quiz_db_connection():
    conn = sqlite3.connect(QUIZ_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def clean_word(word):
    word = word.replace('-', '')
    word = re.sub(r'[0-9]{2,}$', '', word)
    return word


def get_random_word_and_definition():
    conn = get_quiz_db_connection()
    cursor = conn.cursor()
    try:
        # 1. 100% 성공하는 무작위 문제 뽑기
        cursor.execute("SELECT target_code FROM quiz_index ORDER BY RANDOM() LIMIT 1")
        row = cursor.fetchone()
        if not row:
            return None
        target_code = row[0]

        # 2. 뽑힌 번호의 상세 정보 가져오기
        query = """
            SELECT w.word, s.definition, s.pos, w.target_code, s.category, o.language_type
            FROM words w
            JOIN senses s ON w.target_code = s.target_code
            LEFT JOIN original_languages o ON w.target_code = o.target_code
            WHERE w.target_code = ? LIMIT 1
        """
        cursor.execute(query, (target_code,))
        row = cursor.fetchone()
        if row:
            w = clean_word(row["word"])
            definition = re.sub(r'</?sp_no>', '', row["definition"])
            return (
                w, definition, row["pos"], row["target_code"],
                row["category"], row["target_code"], row["language_type"],
            )
    finally:
        conn.close()
    return None


async def async_get_random_word_and_definition():
    return await asyncio.to_thread(get_random_word_and_definition)


def get_wrong_choices(
    exclude_word,
    pos,
    num_choices=4,
    category=None,
    language_type=None,
    related=True,
):
    conn = get_quiz_db_connection()
    cursor = conn.cursor()
    filtered_words = []
    filtered_defs = {}

    def add_to_choices(rows):
        for row in rows:
            if len(filtered_words) >= num_choices:
                break
            w = clean_word(row["word"])
            if w and w != exclude_word and w not in filtered_words:
                filtered_words.append(w)
                filtered_defs[w] = re.sub(r'</?sp_no>', '', row["definition"])

    try:
        if related and category:
            cursor.execute("""
                SELECT w.word, s.definition FROM words w
                JOIN senses s ON w.target_code = s.target_code
                WHERE s.pos = ? AND s.category = ? AND w.word != ?
                ORDER BY RANDOM() LIMIT ?
            """, (pos, category, exclude_word, num_choices))
            add_to_choices(cursor.fetchall())

        if related and len(filtered_words) < num_choices:
            needed = num_choices - len(filtered_words)
            placeholders = ','.join('?' for _ in filtered_words)
            query = f"""
                SELECT w.word, s.definition FROM words w
                JOIN senses s ON w.target_code = s.target_code
                WHERE s.pos = ? AND w.word != ?
                {"AND w.word NOT IN (" + placeholders + ")" if filtered_words else ""}
                ORDER BY RANDOM() LIMIT ?
            """
            params = [pos, exclude_word] + filtered_words + [needed]
            cursor.execute(query, params)
            add_to_choices(cursor.fetchall())

        if len(filtered_words) < num_choices:
            needed = num_choices - len(filtered_words)
            cursor.execute("""
                SELECT w.word, s.definition FROM words w
                JOIN senses s ON w.target_code = s.target_code
                WHERE w.word != ?
                ORDER BY RANDOM() LIMIT ?
            """, (exclude_word, needed * 3))
            add_to_choices(cursor.fetchall())

        return filtered_words, filtered_defs
    finally:
        conn.close()


async def async_get_wrong_choices(*args):
    return await asyncio.to_thread(get_wrong_choices, *args)


class QuizView(discord.ui.View):
    def __init__(
        self,
        user_id,
        word,
        definition,
        correct_idx,
        choices,
        infinite,
        choice_defs,
        no_answer_idx=None,
        user_mention="",
        display_name="",
        ox_word=None,
        streak=0,
    ):
        super().__init__(timeout=QUIZ_TIMEOUT_SECONDS)
        self.deadline = asyncio.get_running_loop().time() + QUIZ_TIMEOUT_SECONDS
        self.user_id = user_id
        self.word = word
        self.definition = definition
        self.correct_idx = correct_idx
        self.choices = choices
        self.infinite = infinite
        self.choice_defs = choice_defs
        self.no_answer_idx = no_answer_idx
        self.user_mention = user_mention
        self.display_name = display_name or str(user_id)
        self.ox_word = ox_word
        self.question = format_question(definition, ox_word)
        self.stage = get_stage_index(streak)
        self.base_reward = calculate_quiz_reward(streak + 1)
        self.wrong_picks: set[int] = set()
        self.message: discord.Message | None = None
        self.cog_ref: "QuizCog | None" = None
        self.answered = False

        for i, choice in enumerate(choices):
            label = "정답 없음" if i == no_answer_idx else choice
            self.add_item(QuizButton(label=label, index=i, view_ref=self))

    def current_reward(self):
        return self.base_reward >> len(self.wrong_picks)

    def can_retry(self):
        return (
            self.stage >= RETRY_START_STAGE
            and self.current_reward() // 2 >= RETRY_MIN_REWARD
        )

    def answer_text(self):
        if self.ox_word is None and self.correct_idx != self.no_answer_idx:
            return f"정답은 **{self.word}**입니다."
        answer = self.choices[self.correct_idx]
        return f"정답은 **{answer}**, 이 뜻의 단어는 **{self.word}**입니다."

    async def disable_all(self, correct_idx=None, answer_word=None, user_idx=None):
        for i, item in enumerate(self.children):
            if not isinstance(item, discord.ui.Button):
                continue
            item.disabled = True
            if correct_idx is not None:
                if i == correct_idx:
                    item.style = discord.ButtonStyle.success
                elif i == user_idx or i in self.wrong_picks:
                    item.style = discord.ButtonStyle.danger
                else:
                    item.style = discord.ButtonStyle.secondary
            if i == self.no_answer_idx and correct_idx == self.no_answer_idx:
                item.label = answer_word if answer_word else "정답 없음"
        if self.message is not None:
            await self.message.edit(view=self)

    async def on_timeout(self):
        if not self.answered and self.message:
            self.answered = True
            self.infinite = False
            self.stop()
            if user_quiz_sessions.get(self.user_id) is self:
                del user_quiz_sessions[self.user_id]
            infinite_quiz_escape_events.pop(self.user_id, None)
            await update_user(
                self.user_id,
                lambda s: (refresh_scores(s), s.__setitem__("quiz_streak", 0)),
            )
            await self.disable_all(correct_idx=self.correct_idx, answer_word=self.word)
            await self.message.edit(
                content=f"{self.display_name} {self.question}\n"
                f"(⏰ 시간 초과! {self.answer_text()})",
                view=self,
            )


class QuizButton(discord.ui.Button):
    def __init__(self, label, index, view_ref: QuizView):
        super().__init__(label=label, style=discord.ButtonStyle.primary, custom_id=f"quiz_{index}")
        self.index = index
        self.view_ref = view_ref

    async def callback(self, interaction: discord.Interaction):
        view = self.view_ref
        if str(interaction.user.id) != view.user_id:
            await interaction.response.send_message("이 퀴즈는 호출자만 답할 수 있습니다!", ephemeral=True)
            return
        if view.answered or self.index in view.wrong_picks:
            return
        if asyncio.get_running_loop().time() >= view.deadline:
            await view.on_timeout()
            await interaction.response.send_message(
                "시간이 초과되어 이번 문제는 미응시 처리되었습니다.",
                ephemeral=True,
            )
            return

        is_correct = self.index == view.correct_idx

        # 재도전: 보상을 절반으로 깎고 같은 문제를 다시 고른다.
        # 상태 변경은 await 전에 끝내 연타가 끼어들지 못하게 한다.
        if not is_correct and view.can_retry():
            view.wrong_picks.add(self.index)
            view.deadline = asyncio.get_running_loop().time() + QUIZ_TIMEOUT_SECONDS
            self.disabled = True
            self.style = discord.ButtonStyle.danger
            await interaction.response.edit_message(
                content=(
                    f"{view.user_mention} {view.question}\n"
                    f"❌ 오답! 이번 문제 보상이 **{view.current_reward()}**(으)로 줄었습니다. 다시 골라주세요."
                ),
                view=view,
            )
            return

        view.answered = True
        view.stop()
        await async_grant_daily_booster(view.user_id)

        def settle_quiz(user_scores):
            refresh_scores(user_scores)
            if not is_correct:
                user_scores["quiz_streak"] = 0
                return 0, 0
            user_scores["quiz_streak"] += 1
            reward = view.current_reward()
            reward += level_reward_bonus(user_scores.get("level"))
            return reward, apply_game_reward(user_scores, reward, exp_rate=0.5)

        user_scores, (reward, bonus) = await update_user(view.user_id, settle_quiz)

        if is_correct:
            result_msg = (
                f"{view.display_name} ⭕ {view.question}\n"
                f"{format_chip_balance(user_scores, reward, bonus)}"
            )
            # '정답 없음'이 정답이거나 OX의 답이 X면 원래 단어를 알려준다.
            is_ox_false = view.ox_word is not None and view.ox_word != view.word
            if view.correct_idx == view.no_answer_idx or is_ox_false:
                result_msg += f"\n💡 {view.answer_text()}"
        else:
            if view.ox_word is not None:
                result_msg = f"{view.display_name} ❌ {view.question}\n💡 {view.answer_text()}"
                if view.ox_word != view.word:
                    wrong_def = view.choice_defs.get(view.ox_word, "사전 뜻을 찾을 수 없습니다.")
                    result_msg += f"\n**{view.ox_word}**의 뜻은 '{wrong_def}'입니다."
            elif self.index == view.no_answer_idx:
                result_msg = f"{view.display_name} ❌ {view.question}\n💡 **정답이 있는 문제였습니다!** {view.answer_text()}"
            else:
                wrong_word = view.choices[self.index]
                wrong_def = view.choice_defs.get(wrong_word, "사전 뜻을 찾을 수 없습니다.")
                result_msg = f"{view.display_name} ❌ {view.question}\n💡 참고: **{wrong_word}**의 뜻은 '{wrong_def}'입니다."
                if view.correct_idx == view.no_answer_idx:
                    result_msg += f"\n{view.answer_text()}"
            if view.stage >= RETRY_START_STAGE:
                result_msg += "\n💀 **게임 오버**"
            view.infinite = False
            result_msg += f"\n{format_chip_balance(user_scores)}"

        await view.disable_all(correct_idx=view.correct_idx, answer_word=view.word, user_idx=self.index)
        await interaction.response.edit_message(content=result_msg, view=view)

        if view.infinite:
            escape_event = infinite_quiz_escape_events.get(view.user_id)
            if escape_event is not None and escape_event.is_set():
                if user_quiz_sessions.get(view.user_id) is view:
                    del user_quiz_sessions[view.user_id]
                if infinite_quiz_escape_events.get(view.user_id) is escape_event:
                    infinite_quiz_escape_events.pop(view.user_id, None)
                return
            assert interaction.channel is not None and view.cog_ref is not None
            next_msg = await interaction.channel.send("문제 준비중...")  # type: ignore[union-attr]
            await view.cog_ref.quiz_set(
                view.user_id,
                next_msg,
                infinite=True,
                user_mention=view.user_mention,
                display_name=view.display_name,
            )
        else:
            infinite_quiz_escape_events.pop(view.user_id, None)
        if not view.infinite and user_quiz_sessions.get(view.user_id) is view:
            del user_quiz_sessions[view.user_id]


class QuizCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def quiz_set(
        self,
        user_id,
        msg,
        infinite=False,
        user_mention="",
        display_name="",
    ):
        escape_event = infinite_quiz_escape_events.get(user_id) if infinite else None
        try:
            word_data = await async_get_random_word_and_definition()
            if not word_data:
                await msg.edit(content="사전 데이터를 불러올 수 없습니다. DB를 확인해 주세요.")
                return
            word, definition, pos, target_code, category, sense_id, language_type = word_data

            user_scores = await async_check_level(user_id)
            streak = int(user_scores.get("quiz_streak", 0) or 0)
            word_choice_count, is_ox, related, include_no_answer = QUIZ_STAGES[
                get_stage_index(streak)
            ]
            # '정답 없음'이 정답일 확률은 버튼 하나 몫(1/6)
            answer_is_none = (
                include_no_answer and random.randrange(word_choice_count + 1) == 0
            )
            wrong_choice_count = word_choice_count - (0 if answer_is_none else 1)
            wrong_choices, wrong_defs = await async_get_wrong_choices(
                word,
                pos,
                wrong_choice_count,
                category,
                language_type,
                related,
            )
            choices = list(wrong_choices)
            if not answer_is_none:
                choices.append(word)
            random.shuffle(choices)

            correct_idx = None if answer_is_none else choices.index(word)
            no_answer_idx = None
            if include_no_answer:
                no_answer_idx = len(choices)
                choices.append("정답 없음")
                if answer_is_none:
                    correct_idx = no_answer_idx

            choice_defs = {word: definition}
            choice_defs.update(wrong_defs)

            ox_word = None
            if is_ox:
                # 오답 후보가 없으면 정답 단어를 제시한다.
                if wrong_choices and random.random() < 0.5:
                    ox_word = wrong_choices[0]
                else:
                    ox_word = word
                choices = ["O", "X"]
                correct_idx = 0 if ox_word == word else 1

            view = QuizView(
                user_id,
                word,
                definition,
                correct_idx,
                choices,
                infinite,
                choice_defs,
                no_answer_idx,
                user_mention,
                display_name,
                ox_word,
                streak,
            )
            view.cog_ref = self
            if escape_event is not None and escape_event.is_set():
                await msg.edit(content="무한퀴즈에서 탈출했습니다!")
                if infinite_quiz_escape_events.get(user_id) is escape_event:
                    infinite_quiz_escape_events.pop(user_id, None)
                return
            await msg.edit(
                content=f"{user_mention} {view.question}",
                view=view,
            )
            if escape_event is not None and escape_event.is_set():
                view.stop()
                await msg.edit(
                    content="무한퀴즈에서 탈출했습니다!",
                    view=None,
                )
                if infinite_quiz_escape_events.get(user_id) is escape_event:
                    infinite_quiz_escape_events.pop(user_id, None)
                return
            view.message = msg
            user_quiz_sessions[user_id] = view

        except Exception:
            logger.exception("퀴즈 준비 중 오류 발생 (user_id=%s)", user_id)
            await msg.edit(content="퀴즈를 준비하지 못했습니다. 잠시 후 다시 시도해주세요.")
            if (
                escape_event is not None
                and infinite_quiz_escape_events.get(user_id) is escape_event
            ):
                infinite_quiz_escape_events.pop(user_id, None)

    @commands.command(name='퀴즈')
    async def quiz(self, ctx):
        user_id = str(ctx.author.id)
        if user_id in user_quiz_sessions or user_id in infinite_quiz_escape_events:
            await ctx.send("이전 퀴즈를 먼저 풀어주세요.", delete_after=5)
            return
        booster_result = await async_grant_daily_booster(user_id)
        msg = await ctx.send("퀴즈 준비중...")
        await self.quiz_set(
            user_id,
            msg,
            user_mention=ctx.author.mention,
            display_name=ctx.author.display_name,
        )
        await send_daily_notice(ctx, booster_result)

    @commands.command(name='무한퀴즈')
    async def quizinf(self, ctx):
        user_id = str(ctx.author.id)
        if user_id in user_quiz_sessions or user_id in infinite_quiz_escape_events:
            await ctx.send("이전 퀴즈를 먼저 풀어주세요.", delete_after=5)
            return
        escape_event = asyncio.Event()
        infinite_quiz_escape_events[user_id] = escape_event
        booster_result = None
        try:
            booster_result = await async_grant_daily_booster(user_id)
            msg = await ctx.send("퀴즈 준비중...")
            await self.quiz_set(
                user_id,
                msg,
                infinite=True,
                user_mention=ctx.author.mention,
                display_name=ctx.author.display_name,
            )
        except Exception:
            if infinite_quiz_escape_events.get(user_id) is escape_event:
                infinite_quiz_escape_events.pop(user_id, None)
            raise
        finally:
            await send_daily_notice(ctx, booster_result)

    @commands.command(name='탈출')
    async def escape_infinite_game(self, ctx):
        user_id = str(ctx.author.id)
        escape_event = infinite_quiz_escape_events.get(user_id)
        view = user_quiz_sessions.get(user_id)
        if escape_event is not None:
            if view is not None and view.infinite:
                if asyncio.get_running_loop().time() >= view.deadline:
                    await view.on_timeout()
                    await ctx.send(
                        "느려. (퀴즈 제한 시간이 먼저 끝나버렸습니다...)"
                    )
                    return
                if view.answered:
                    await ctx.send(
                        "무르기 없기... (이미 답을 제출해서, 다음 문제에서 다시 탈출해주세요.)",
                        delete_after=5,
                    )
                    return
                if view.wrong_picks:
                    await ctx.send(
                        "재도전 중에는 탈출할 수 없습니다. 이 문제를 먼저 풀어주세요.",
                        delete_after=5,
                    )
                    return
            escape_event.set()
            if view is not None and view.infinite:
                view.infinite = False
                view.answered = True
                view.stop()
                for item in view.children:
                    if isinstance(item, discord.ui.Button):
                        item.disabled = True
                if user_quiz_sessions.get(user_id) is view:
                    user_quiz_sessions.pop(user_id, None)
                if infinite_quiz_escape_events.get(user_id) is escape_event:
                    infinite_quiz_escape_events.pop(user_id, None)
                if view.message is not None:
                    await view.message.edit(
                        content=f"{view.display_name} 무한퀴즈에서 탈출했습니다.",
                        view=view,
                    )
            return

        # 무한타자연습·필사·내용추가는 공통 SessionManager로 탈출 신호를 전달한다.
        if text_sessions.request_escape(user_id):
            return
        await ctx.send(
            "진행 중인 무한퀴즈, 무한타자연습, 필사 또는 내용추가가 없습니다.",
            delete_after=5,
        )


async def setup(bot):
    await bot.add_cog(QuizCog(bot))
