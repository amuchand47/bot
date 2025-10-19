import os
import json
import time
import logging
from dataclasses import dataclass, field
from typing import Dict, List, Set

from telegram import Update, Poll
from telegram.ext import (
    Application,
    CommandHandler,
    PollAnswerHandler,
    ContextTypes,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")  # export BOT_TOKEN="123456:ABC..."
QUESTIONS_PATH = os.getenv("QUESTIONS_PATH", "qs.json")
OPEN_PERIOD = 10  # seconds per question

# Per-chat quiz session
@dataclass
class QuizSession:
    chat_id: int
    questions: List[dict]
    idx: int = 0
    poll_to_qindex: Dict[str, int] = field(default_factory=dict)  # poll_id -> qindex
    poll_started_at: Dict[str, float] = field(default_factory=dict)  # poll_id -> ts
    poll_answered_users: Dict[str, Set[int]] = field(default_factory=dict)  # poll_id -> user_ids
    scores: Dict[int, Dict] = field(default_factory=dict)  # user_id -> {'name': str, 'score': int, 'time': float}
    active_poll_id: str | None = None

# Global state
SESSIONS: Dict[int, QuizSession] = {}  # chat_id -> session
POLL_TO_CHAT: Dict[str, int] = {}      # poll_id -> chat_id
QUESTIONS_CACHE: List[dict] | None = None


def load_questions(path: str) -> List[dict]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    questions = data["questions"] if isinstance(data, dict) else data
    if not isinstance(questions, list) or not questions:
        raise ValueError("questions.json must be a non-empty list or {\"questions\": [...]}")

    for i, q in enumerate(questions, start=1):
        if "question" not in q or "options" not in q or "answer" not in q:
            raise ValueError(f"Question {i} is missing required fields (question, options, answer)")
        if not isinstance(q["options"], list) or len(q["options"]) < 2:
            raise ValueError(f"Question {i} must have at least 2 options")
        if not isinstance(q["answer"], int) or not (0 <= q["answer"] < len(q["options"])):
            raise ValueError(f"Question {i} has invalid 'answer' index")
    return questions


def user_display_name(u) -> str:
    # Prefer @username, else First Last
    if u.username:
        return f"@{u.username}"
    name = u.first_name or ""
    if u.last_name:
        name += f" {u.last_name}"
    return name.strip() or str(u.id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Hi! Add me to your group and use /quiz to start a 10-second-per-question quiz.\n"
        "Make sure I can send polls and that the group allows me to post."
    )


async def quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in {"group", "supergroup"}:
        await update.message.reply_text("Please run /quiz in a group or supergroup.")
        return

    if chat.id in SESSIONS:
        await update.message.reply_text("A quiz is already running in this chat. Use /stopquiz to cancel it.")
        return

    global QUESTIONS_CACHE
    if QUESTIONS_CACHE is None:
        try:
            QUESTIONS_CACHE = load_questions(QUESTIONS_PATH)
        except Exception as e:
            logger.exception("Failed to load questions")
            await update.message.reply_text(f"Couldn't load questions: {e}")
            return

    # Optional: shuffle questions; comment out if you want fixed order
    # import random; random.shuffle(QUESTIONS_CACHE)

    session = QuizSession(chat_id=chat.id, questions=list(QUESTIONS_CACHE))
    SESSIONS[chat.id] = session

    await update.message.reply_text(
        f"Starting quiz with {len(session.questions)} questions. You have {OPEN_PERIOD} seconds per question!\n"
        "Note: Polls are non-anonymous so we can score your answers."
    )
    await send_next_question(context, session)


async def stopquiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    sess = SESSIONS.pop(chat.id, None)
    if not sess:
        await update.message.reply_text("No active quiz in this chat.")
        return
    await update.message.reply_text("Quiz stopped.")

async def send_next_question(context: ContextTypes.DEFAULT_TYPE, session: QuizSession):
    if session.idx >= len(session.questions):
        await finish_quiz(context, session)
        return

    q = session.questions[session.idx]
    msg = await context.bot.send_poll(
        chat_id=session.chat_id,
        question=q["question"],
        options=q["options"],
        type=Poll.QUIZ,
        correct_option_id=q["answer"],
        is_anonymous=False,
        open_period=OPEN_PERIOD,
        allows_multiple_answers=False,
    )

    poll_id = msg.poll.id
    session.active_poll_id = poll_id
    session.poll_to_qindex[poll_id] = session.idx
    session.poll_started_at[poll_id] = time.monotonic()
    session.poll_answered_users[poll_id] = set()
    POLL_TO_CHAT[poll_id] = session.chat_id

    # Schedule next question a bit after the poll closes
    delay = OPEN_PERIOD + 1.0
    context.application.job_queue.run_once(
        callback=next_question_job,
        when=delay,
        data={"chat_id": session.chat_id, "poll_id": poll_id},
        name=f"next_q_{session.chat_id}_{poll_id}",
    )
    
async def next_question_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    chat_id = data.get("chat_id")
    poll_id = data.get("poll_id")
    session = SESSIONS.get(chat_id)
    if not session:
        return

    # Only advance if we're still on the same poll (avoid double-advance)
    if session.active_poll_id == poll_id:
        session.idx += 1
        session.active_poll_id = None
        await send_next_question(context, session)

async def on_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ans = update.poll_answer
    poll_id = ans.poll_id
    user = ans.user
    option_ids = ans.option_ids or []

    chat_id = POLL_TO_CHAT.get(poll_id)
    if chat_id is None:
        return
    session = SESSIONS.get(chat_id)
    if session is None:
        return

    # Ensure we only count the user's first answer for this poll
    answered_set = session.poll_answered_users.get(poll_id)
    if answered_set is None:
        return
    if user.id in answered_set:
        return

    qindex = session.poll_to_qindex.get(poll_id)
    if qindex is None:
        return
    question = session.questions[qindex]
    correct_idx = question["answer"]

    # Consider valid only if exactly one option selected
    is_correct = len(option_ids) == 1 and option_ids[0] == correct_idx

    # Init user score record if needed
    rec = session.scores.setdefault(user.id, {"name": user_display_name(user), "score": 0, "time": 0.0})

    if is_correct:
        rec["score"] += 1
        start_ts = session.poll_started_at.get(poll_id, time.monotonic())
        rec["time"] += max(0.0, time.monotonic() - start_ts)

    answered_set.add(user.id)


async def finish_quiz(context: ContextTypes.DEFAULT_TYPE, session: QuizSession):
    # Build leaderboard
    total_questions = len(session.questions)
    standings = [
        (uid, data["name"], data["score"], round(data["time"], 3))
        for uid, data in session.scores.items()
    ]

    if not standings:
        await context.bot.send_message(
            chat_id=session.chat_id,
            text=f"Quiz finished! No answers recorded."
        )
        SESSIONS.pop(session.chat_id, None)
        return

    # Sort by score desc, then by total time asc (faster wins)
    standings.sort(key=lambda x: (-x[2], x[3]))

    lines = ["🏁 Quiz finished!", f"Questions: {total_questions}", "", "🏆 Winners:"]
    for i, (_, name, score, t) in enumerate(standings, start=1):
        lines.append(f"{i}. {name} — {score}/{total_questions} (time: {t:.2f}s)")

    await context.bot.send_message(
        chat_id=session.chat_id,
        text="\n".join(lines)
    )

    # Cleanup
    for pid in list(session.poll_to_qindex.keys()):
        POLL_TO_CHAT.pop(pid, None)
    SESSIONS.pop(session.chat_id, None)


def main():
    if not BOT_TOKEN:
        raise SystemExit("Please set BOT_TOKEN environment variable with your bot token")

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("quiz", quiz))
    app.add_handler(CommandHandler("stopquiz", stopquiz))
    app.add_handler(PollAnswerHandler(on_poll_answer))

    # Only need message, poll_answer. Poll close is handled via scheduler.
    app.run_polling(
        allowed_updates=["message", "poll_answer"],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()