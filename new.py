import os
import json
import logging
from typing import Dict, Any

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, Poll
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, PollAnswerHandler,
    ContextTypes
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

QUIZ_FILE = os.getenv("QUIZ_FILE", "quizzes.json")


def load_quizzes(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if "quizzes" not in data or not isinstance(data["quizzes"], list):
        raise ValueError("Invalid JSON: root must contain 'quizzes' list")

    quizzes = {}
    for i, qz in enumerate(data["quizzes"]):
        slug = qz.get("id") or f"quiz_{i}"
        title = qz.get("title", slug)
        description = qz.get("description", "")
        questions = qz.get("questions", [])
        if not questions:
            logger.warning("Quiz '%s' has no questions; skipping.", title)
            continue
        # Minimal validation
        for qi, q in enumerate(questions):
            if "question" not in q or "options" not in q or "correct_option_id" not in q:
                raise ValueError(f"Question {qi} in quiz '{title}' is missing required fields")
            if not (2 <= len(q["options"]) <= 10):
                raise ValueError(f"Question {qi} in quiz '{title}': options must be 2-10")
            if not (0 <= q["correct_option_id"] < len(q["options"])):
                raise ValueError(f"Question {qi} in quiz '{title}': correct_option_id out of range")

        quizzes[slug] = {
            "title": title,
            "description": description,
            "questions": questions,
        }
    return quizzes


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    quizzes = context.application.bot_data.get("quizzes", {})
    if not quizzes:
        await update.message.reply_text(
            "No quizzes loaded. Place a JSON file at 'quizzes.json' or set QUIZ_FILE env var, then /reload."
        )
        return

    keyboard = [
        [InlineKeyboardButton(qz["title"], callback_data=f"quiz|{slug}")]
        for slug, qz in quizzes.items()
    ]
    await update.message.reply_text(
        "Choose a quiz:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def reload_quizzes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    path = os.getenv("QUIZ_FILE", QUIZ_FILE)
    try:
        quizzes = load_quizzes(path)
        context.application.bot_data["quizzes"] = quizzes
        await update.message.reply_text(f"Reloaded {len(quizzes)} quiz(zes) from {path}.")
    except Exception as e:
        logger.exception("Failed to reload quizzes")
        await update.message.reply_text(f"Failed to load quizzes: {e}")


async def select_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not query or not query.data or not query.data.startswith("quiz|"):
        return

    slug = query.data.split("|", 1)[1]
    quizzes = context.application.bot_data.get("quizzes", {})
    quiz = quizzes.get(slug)
    if not quiz:
        await query.edit_message_text("Quiz not found.")
        return

    # Initialize user session
    context.user_data["session"] = {
        "quiz_key": slug,
        "index": 0,
        "score": 0,
        "total": len(quiz["questions"]),
    }

    header = f"Starting: {quiz['title']}"
    if quiz.get("description"):
        header += f"\n{quiz['description']}"
    await query.edit_message_text(header)

    await send_next_question(context, chat_id=query.message.chat.id, user_id=query.from_user.id)


async def send_next_question(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    session = context.user_data.get("session")
    if not session:
        return

    quizzes = context.application.bot_data["quizzes"]
    quiz = quizzes[session["quiz_key"]]
    idx = session["index"]

    if idx >= len(quiz["questions"]):
        # Quiz finished
        score = session["score"]
        total = session["total"]
        context.user_data["session"] = None
        await context.bot.send_message(chat_id, f"All done! Your score: {score}/{total} ✅")
        await context.bot.send_message(chat_id, "Use /start to try another quiz.")
        return

    q = quiz["questions"][idx]
    explanation = q.get("explanation")
    if explanation and len(explanation) > 200:
        explanation = explanation[:200]

    msg = await context.bot.send_poll(
        chat_id=chat_id,
        question=q["question"],
        options=q["options"],
        type=Poll.QUIZ,
        correct_option_id=q["correct_option_id"],
        explanation=explanation,
        is_anonymous=False,  # needed to receive PollAnswer updates
    )

    poll_id = msg.poll.id
    # Map poll -> context we need when answer arrives
    context.application.bot_data.setdefault("polls", {})
    context.application.bot_data["polls"][poll_id] = {
        "chat_id": chat_id,
        "user_id": user_id,
        "quiz_key": session["quiz_key"],
        "q_index": idx,
        "correct_option_id": q["correct_option_id"],
    }


async def on_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    poll_id = answer.poll_id

    mapping = context.application.bot_data.get("polls", {}).pop(poll_id, None)
    if not mapping:
        return  # Unknown or already processed

    uid = answer.user.id
    if uid != mapping["user_id"]:
        # Ignore answers from other users (e.g., in groups)
        return

    selected = answer.option_ids[0] if answer.option_ids else None
    if selected is None:
        return

    # Access this user's session
    session = context.user_data.get("session")
    if not session or session.get("quiz_key") != mapping["quiz_key"]:
        return  # Stale or mismatched

    if selected == mapping["correct_option_id"]:
        session["score"] += 1

    # Move to next question
    session["index"] = mapping["q_index"] + 1
    await send_next_question(context, chat_id=mapping["chat_id"], user_id=uid)

# token = 7819736219:AAEGddzO4p7k0c-pTDllp0e92g9ph_eDFFc
def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        print("Please set BOT_TOKEN environment variable.")
        return

    application = Application.builder().token(token).build()

    # Load quizzes on startup
    try:
        quizzes = load_quizzes(QUIZ_FILE)
    except Exception as e:
        logger.error("Error loading quizzes: %s", e)
        quizzes = {}

    application.bot_data["quizzes"] = quizzes
    application.bot_data["polls"] = {}

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("reload", reload_quizzes))
    application.add_handler(CallbackQueryHandler(select_quiz, pattern=r"^quiz\|"))
    application.add_handler(PollAnswerHandler(on_poll_answer))

    logger.info("Bot is running...")
    application.run_polling()


if __name__ == "__main__":
    main()