import os
import re
import html
import threading
from datetime import datetime, timezone, timedelta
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
    MessageReactionHandler,
    filters,
)

TOKEN = os.environ.get("BOT_TOKEN")
MONGO_URI = os.environ.get("MONGO_URI")

ADMIN_ID = 8998358639

KEEP_DAYS = 2
LOG_KEEP_DAYS = 2
WAIT_SECONDS = 5

BD_TZ = timezone(timedelta(hours=6))

URL_RE = re.compile(r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+)", re.IGNORECASE)

# ---------- ডাটাবেস ----------
mongo = MongoClient(MONGO_URI)
db = mongo["linkbot"]

links_col = db["links"]
links_col.create_index(
    [("created_at", ASCENDING)],
    expireAfterSeconds=KEEP_DAYS * 24 * 60 * 60,
)
links_col.create_index(
    [("chat_id", ASCENDING), ("key", ASCENDING)],
    unique=True,
)

log_col = db["link_log"]
log_col.create_index(
    [("created_at", ASCENDING)],
    expireAfterSeconds=LOG_KEEP_DAYS * 24 * 60 * 60,
)
log_col.create_index([("chat_id", ASCENDING), ("created_at", ASCENDING)])

# রিয়াকশনের হিসাব: একজন ইউজার একটা পোস্টে একটা রেকর্ড
reaction_col = db["reaction_log"]
reaction_col.create_index(
    [("created_at", ASCENDING)],
    expireAfterSeconds=LOG_KEEP_DAYS * 24 * 60 * 60,
)
reaction_col.create_index(
    [("chat_id", ASCENDING), ("message_id", ASCENDING), ("user_id", ASCENDING)],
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


# ---------- রিপোর্ট ----------
def display_name(user) -> str:
    if user.username:
        return f"@{user.username}"
    return user.full_name or str(user.id)


def day_range(day_offset: int):
    now_bd = datetime.now(BD_TZ)
    start_bd = (now_bd - timedelta(days=day_offset)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    end_bd = start_bd + timedelta(days=1)
    return start_bd.astimezone(timezone.utc), end_bd.astimezone(timezone.utc)


def build_report(chat_id: int, day_offset: int, title: str) -> str:
    start_utc, end_utc = day_range(day_offset)

    pipeline = [
        {
            "$match": {
                "chat_id": chat_id,
                "created_at": {"$gte": start_utc, "$lt": end_utc},
            }
        },
        {"$sort": {"created_at": 1}},
        {
            "$group": {
                "_id": "$user_id",
                "name": {"$last": "$name"},
                "total": {"$sum": 1},
                "dups": {"$sum": {"$cond": ["$is_dup", 1, 0]}},
            }
        },
        {"$sort": {"total": -1}},
    ]
    rows = list(log_col.aggregate(pipeline))

    if not rows:
        return f"📊 {title}\n\n🔗 লিংকের হিসাব\nএই সময়ে কেউ কোনো লিংক দেয়নি।"

    lines = [f"📊 {title}", "", "🔗 লিংকের হিসাব"]
    total_all = 0
    dups_all = 0
    for i, r in enumerate(rows, start=1):
        total_all += r["total"]
        dups_all += r["dups"]
        lines.append(
            f"{i}. {r['name']} — লিংক: {r['total']}, ডুপ্লিকেট: {r['dups']}"
        )
    lines.append("")
    lines.append(
        f"মোট {len(rows)} জন, মোট লিংক {total_all}টি, মোট ডুপ্লিকেট {dups_all}টি।"
    )
    return "\n".join(lines)


def build_reaction_report(chat_id: int, day_offset: int, title: str) -> str:
    start_utc, end_utc = day_range(day_offset)

    pipeline = [
        {
            "$match": {
                "chat_id": chat_id,
                "created_at": {"$gte": start_utc, "$lt": end_utc},
            }
        },
        {"$sort": {"created_at": 1}},
        {
            "$group": {
                "_id": "$user_id",
                "name": {"$last": "$name"},
                "posts": {"$sum": 1},
                "reactions": {"$sum": "$count"},
            }
        },
        {"$sort": {"reactions": -1}},
    ]
    rows = list(reaction_col.aggregate(pipeline))

    if not rows:
        return f"❤️ {title} - রিয়াকশনের হিসাব\n\nএই সময়ে কেউ কোনো রিয়াকশন দেয়নি।"

    lines = [f"❤️ {title} - রিয়াকশনের হিসাব", ""]
    posts_all = 0
    react_all = 0
    for i, r in enumerate(rows, start=1):
        posts_all += r["posts"]
        react_all += r["reactions"]
        lines.append(
            f"{i}. {r['name']} — রিয়াকশন: {r['reactions']}, পোস্ট: {r['posts']}"
        )
    lines.append("")
    lines.append(
        f"মোট {len(rows)} জন, মোট রিয়াকশন {react_all}টি, মোট পোস্ট {posts_all}টি।"
    )
    return "\n".join(lines)


async def send_long(message, text: str):
    while text:
        chunk = text[:3900]
        if len(text) > 3900:
            cut = chunk.rfind("\n")
            if cut > 0:
                chunk = chunk[:cut]
        await message.reply_text(chunk)
        text = text[len(chunk):].lstrip("\n")


# ---------- মেসেজ হ্যান্ডলার ----------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not message or not chat or not user or user.is_bot:
        return
    text = (message.text or "").strip()

    if chat.type == "private":
        if user.id != ADMIN_ID:
            return
        if text not in ("আজকের রিপোর্ট", "গতকালের রিপোর্ট"):
            return
        group_doc = db["settings"].find_one({"_id": "group"})
        if not group_doc:
            await message.reply_text("এখনো গ্রুপে কোনো লিংক আসেনি, তাই হিসাব নেই।")
            return
        group_id = group_doc["chat_id"]
        offset = 0 if text == "আজকের রিপোর্ট" else 1
        # প্রথমে লিংকের হিসাব, তারপর রিয়াকশনের হিসাব
        await send_long(message, build_report(group_id, offset, text))
        await send_long(message, build_reaction_report(group_id, offset, text))
        return

    if chat.type not in ("group", "supergroup"):
        return

    db["settings"].update_one(
        {"_id": "group"},
        {"$set": {"chat_id": chat.id}},
        upsert=True,
    )

    links = extract_links(message)
    if not links:
        return

    now = datetime.now(timezone.utc)
    name = display_name(user)
    duplicates = 0
    log_rows = []

    for key in links:
        is_dup = False
        try:
            links_col.insert_one(
                {
                    "chat_id": chat.id,
                    "key": key,
                    "user_id": user.id,
                    "message_id": message.message_id,
                    "created_at": now,
                }
            )
        except DuplicateKeyError:
            is_dup = True
            duplicates += 1

        log_rows.append(
            {
                "chat_id": chat.id,
                "user_id": user.id,
                "name": name,
                "key": key,
                "is_dup": is_dup,
                "created_at": now,
            }
        )

    if log_rows:
        log_col.insert_many(log_rows)

    if duplicates == 0:
        return

    pending_key = f"pending_{chat.id}_{user.id}"
    pending = context.bot_data.get(pending_key)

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


# ---------- রিয়াকশন হ্যান্ডলার ----------
async def handle_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    r = update.message_reaction
    if not r or not r.user or r.user.is_bot:
        return
    chat = r.chat
    if chat.type not in ("group", "supergroup"):
        return

    db["settings"].update_one(
        {"_id": "group"},
        {"$set": {"chat_id": chat.id}},
        upsert=True,
    )

    key = {
        "chat_id": chat.id,
        "message_id": r.message_id,
        "user_id": r.user.id,
    }
    count = len(r.new_reaction)

    # রিয়াকশন তুলে নিলে হিসাব থেকেও বাদ
    if count == 0:
        reaction_col.delete_one(key)
        return

    reaction_col.update_one(
        key,
        {
            "$set": {
                "name": display_name(r.user),
                "count": count,
                "created_at": datetime.now(timezone.utc),
            }
        },
        upsert=True,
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
    app.add_handler(MessageReactionHandler(handle_reaction))
    print("বট চালু হয়েছে...")
    # message_reaction আপডেট পেতে এটা না দিলে রিয়াকশন আসবে না
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
