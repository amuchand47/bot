import os
import re
import logging
import asyncio
import httpx

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
# Regex to detect common YouTube URL formats
YOUTUBE_RE = re.compile(
    r"(https?://)?(www\.)?(youtube\.com/watch\?v=[\w-]{11}([^\s]*)?|youtu\.be/[\w-]{11}([^\s]*)?|youtube\.com/shorts/[\w-]{11}([^\s]*)?)",
    re.IGNORECASE,
)

async def fetch_youtube_oembed(url: str) -> dict | None:
    """Fetch oEmbed metadata from YouTube (title, author, thumbnail)."""
    oembed_url = "https://www.youtube.com/oembed"
    params = {"url": url, "format": "json"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(oembed_url, params=params)
            r.raise_for_status()
            return r.json()
    except httpx.HTTPError as e:
        logger.warning(f"oEmbed lookup failed for {url}: {e}")
        return None

def extract_youtube_url(text: str) -> str | None:
    m = YOUTUBE_RE.search(text or "")
    if not m:
        return None
    url = m.group(0)
    # Normalize protocol
    if not url.lower().startswith("http"):
        url = "https://" + url
    return url

def watch_button(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup.from_button(
        InlineKeyboardButton(text="▶️ Watch on YouTube", url=url)
    )

async def send_yt_preview(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    meta = await fetch_youtube_oembed(url)
    if meta:
        title = meta.get("title", "YouTube video")
        author = meta.get("author_name", "Unknown")
        text = f"▶️ {title}\nby {author}\n\n{url}"
    else:
        text = url  # Telegram will still try to render the preview/player

    # Important: include the raw URL in the message so Telegram renders the inline player
    await update.effective_chat.send_message(
        text=text,
        disable_web_page_preview=False,
        reply_markup=watch_button(url),
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Send me a YouTube link (or use /yt <url>) and I'll post it with an inline player.\n"
        "Note: I don't download or re-host videos; playback happens via YouTube's player in Telegram."
        "\n\nTip (groups): Disable BotFather privacy mode if you want me to auto-detect links."
    )

async def yt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /yt <youtube_url>")
        return
    url = extract_youtube_url(" ".join(context.args))
    if not url:
        await update.message.reply_text("That doesn’t look like a valid YouTube link.")
        return
    await send_yt_preview(update, context, url)

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Auto-detect YouTube links in any message
    url = extract_youtube_url(update.effective_message.text or "")
    if not url:
        return
    await send_yt_preview(update, context, url)

def main():
    token = BOT_TOKEN or ""
    if not token:
        raise SystemExit("Please set BOT_TOKEN environment variable")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("yt", yt_cmd))
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), on_text))

    # Run
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()