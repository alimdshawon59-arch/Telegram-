import os
import re
import html
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit, urlunsplit

from pymongo import MongoClient, ASCENDING
from pymongo.errors import DuplicateKeyError
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")

KEEP_DAYS = 2          # লিংক কত দিন মনে রাখবে
WAIT_SECONDS = 5       # একসাথে অনেক লিংক দিলে এত সেকেন্ড অপেক্ষা করে একটাই ওয়ার্নিং দেবে

URL_RE = re.compile(r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+)", re.IGNORECASE)

# ---------- ডাটাবেস ----------
mongo = MongoClient(MONGO_URI)
links_col = mongo["linkbot"]["links"]
links_col.create_index(
    [("created_at", ASCENDING)],
    expireAfterSeconds=KEEP_DAYS * 24 * 60 * 60,
)
links_col.create_index(
    [("chat_id", ASCENDING), ("key", ASCENDING)],
    unique=True,
)


# ---------- লিংক পরিষ্কার করা ----------
def normalize(url: str) -> str:
    url = url.strip().rstrip(".,;:!?)]}>")
    if url.lower().startswith("www."):
        url = "https://" + url
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/")
    return urlunsplit(("https", host, path, parts.query, ""))


def extract_links(message) -> set:
    found = set()
    texts = []
    if message.text:
        texts.append((message.text, message.entities or []))
    if message.caption:
        texts.append((message.caption, message.caption_entities or []))
    for text, entities in texts:
        for m in URL_RE.findall(text):
            found.add(normalize(m))
        for ent in entities:
            if ent.type == "text_link" and ent.url:
                found.add(normalize(ent.url))
    return found


# ---------- ওয়ার্নিং পাঠানো ----------
async def send_warning(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    chat_id = data["chat_id"]
    user_id = data["user_id"]
    pending_key = f"pending_{chat_id}_{user_id}"

    # চূড়ান্ত গণনা নিয়ে পেন্ডিং মুছে ফেলা
    context.bot_data.pop(pending_key, None)
    count = data["count"]

    if data.get("username"):
        mention = f"@{html.escape(data['username'])}"
    else:
        name = html.escape(data["first_name"])
        mention = f'<a href="tg://user?id={user_id}">{name}</a>'

    text = (
        f"⚠️ {mention}, আপনি {count}টি লিংক ডুপ্লিকেট করেছেন।\n"
        f"আপনাকে লাস্ট ওয়ার্নিং দেওয়া হলো, আপনি আপনার কাজটা সুন্দরভাবে করুন।"
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
    )


# ---------- মেসেজ হ্যান্ডলার ----------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat or not user or user.is_bot:
        return
    if chat.type not in ("group", "supergroup"):
        return

    links = extract_links(message)
    if not links:
        return

    duplicates = 0
    for key in links:
        try:
            links_col.insert_one(
                {
                    "chat_id": chat.id,
                    "key": key,
                    "user_id": user.id,
                    "message_id": message.message_id,
                    "created_at": datetime.now(timezone.utc),
                }
            )
        except DuplicateKeyError:
            duplicates += 1

    if duplicates == 0:
        return

    pending_key = f"pending_{chat.id}_{user.id}"
    pending = context.bot_data.get(pending_key)

    # আগের অপেক্ষমাণ গণনা থাকলে যোগ করে টাইমার নতুন করে ধরা
    if pending:
        duplicates += pending["count"]
        for job in context.job_queue.get_jobs_by_name(pending_key):
            job.schedule_removal()

    context.bot_data[pending_key] = {"count": duplicates}
    context.job_queue.run_once(
        send_warning,
        when=WAIT_SECONDS,
        name=pending_key,
        data={
            "chat_id": chat.id,
            "user_id": user.id,
            "username": user.username,
            "first_name": user.first_name or "বন্ধু",
            "count": duplicates,
        },
    )


# ---------- ঘুম ঠেকানোর ওয়েব সার্ভার ----------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN সেট করা নেই।")
    if not MONGO_URI:
        raise SystemExit("MONGO_URI সেট করা নেই।")

    start_health_server()

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            handle_message,
        )
    )
    print("বট চালু হয়েছে...")
    app.run_polling()


if __name__ == "__main__":
    main()
