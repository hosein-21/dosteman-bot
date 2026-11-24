"""Dosteman: a personal Telegram assistant (secretary + all-round AI helper)."""
import functools
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tehran"))
DB_PATH = os.getenv("DB_PATH", "assistant.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dosteman")

client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_KEY) if ANTHROPIC_KEY else None
history: list[dict] = []
MAX_MESSAGES = 20

SYSTEM = (
    "تو «دوستمن» هستی؛ منشی شخصی و دستیار همه‌فن‌حریف صاحب این ربات. "
    "به زبانی که کاربر می‌نویسد (معمولاً فارسی) پاسخ بده، کوتاه، دقیق و مودبانه. "
    "در نوشتن متن، ترجمه، خلاصه‌سازی، برنامه‌ریزی، پاسخ به سؤال‌ها و ایده‌دادن کمک کن. "
    "اگر کاربر برای یادآوری یا یادداشت درخواست داد، او را به دستورهای /remind و /note راهنمایی کن."
)

HELP = (
    "سلام! من دوستمن، منشی و دستیار شما هستم.\n\n"
    "یادآوری:\n"
    "/remind 30m تماس با علی\n"
    "/remind 2h نان بخرم\n"
    "/remind 18:30 جلسه\n"
    "/reminders لیست یادآوری‌ها\n"
    "/cancel 3 حذف یادآوری شماره ۳\n\n"
    "یادداشت:\n"
    "/note متن یادداشت\n"
    "/notes لیست یادداشت‌ها\n"
    "/delnote 2 حذف یادداشت\n\n"
    "هر پیام معمولی دیگه رو با هوش مصنوعی جواب می‌دم.\n"
    "/clear پاک کردن حافظه گفتگو"
)

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2)


# ---------- database ----------
def run(sql, args=(), fetch=False):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(sql, args)
        rows = cur.fetchall() if fetch else None
        con.commit()
        return rows if fetch else cur.lastrowid
    finally:
        con.close()


def init_db():
    run(
        "CREATE TABLE IF NOT EXISTS notes("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created TEXT NOT NULL)"
    )
    run(
        "CREATE TABLE IF NOT EXISTS reminders("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, "
        "text TEXT NOT NULL, due TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)"
    )


# ---------- helpers ----------
def owner_only(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or user.id != OWNER_ID:
            if update.message:
                await update.message.reply_text("این ربات خصوصیه.")
            return
        return await fn(update, context)

    return wrapper


def parse_when(token: str):
    t = token.translate(DIGITS).lower()
    now = datetime.now(TZ)
    m = re.fullmatch(r"(\d+)([mhd])", t)
    if m:
        n = int(m[1])
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[m[2]]
        return now + delta
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
    if m:
        h, mi = int(m[1]), int(m[2])
        if h > 23 or mi > 59:
            return None
        due = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if due <= now:
            due += timedelta(days=1)
        return due
    return None


async def fire_reminder(context: ContextTypes.DEFAULT_TYPE):
    d = context.job.data
    await context.bot.send_message(d["chat_id"], f"⏰ یادآوری: {d['text']}")
    run("UPDATE reminders SET done=1 WHERE id=?", (d["id"],))


def schedule(job_queue, rid: int, chat_id: int, text: str, due: datetime):
    delay = max(3.0, (due - datetime.now(TZ)).total_seconds())
    job_queue.run_once(
        fire_reminder,
        when=delay,
        data={"id": rid, "chat_id": chat_id, "text": text},
        name=f"rem-{rid}",
    )


# ---------- commands ----------
@owner_only
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP)


@owner_only
async def remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("مثال: /remind 30m تماس با علی\nیا: /remind 18:30 جلسه")
        return
    due = parse_when(args[0])
    if not due:
        await update.message.reply_text("زمان نامعتبره. مثال: 30m ، 2h ، 1d ، 18:30")
        return
    text = " ".join(args[1:])
    chat_id = update.effective_chat.id
    rid = run(
        "INSERT INTO reminders(chat_id, text, due) VALUES (?,?,?)",
        (chat_id, text, due.isoformat()),
    )
    schedule(context.job_queue, rid, chat_id, text, due)
    await update.message.reply_text(f"✅ یادآوری #{rid} تنظیم شد برای {due:%Y-%m-%d %H:%M}")


@owner_only
async def reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = run("SELECT * FROM reminders WHERE done=0 ORDER BY due", fetch=True)
    if not rows:
        await update.message.reply_text("یادآوری فعالی نیست.")
        return
    lines = [
        f"#{r['id']} | {datetime.fromisoformat(r['due']):%m-%d %H:%M} | {r['text']}"
        for r in rows
    ]
    await update.message.reply_text("\n".join(lines))


@owner_only
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].translate(DIGITS).isdigit():
        await update.message.reply_text("مثال: /cancel 3")
        return
    rid = int(context.args[0].translate(DIGITS))
    run("UPDATE reminders SET done=1 WHERE id=?", (rid,))
    for job in context.job_queue.get_jobs_by_name(f"rem-{rid}"):
        job.schedule_removal()
    await update.message.reply_text(f"یادآوری #{rid} حذف شد.")


@owner_only
async def note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text("مثال: /note شماره حساب علی ...")
        return
    nid = run(
        "INSERT INTO notes(text, created) VALUES (?,?)",
        (text, datetime.now(TZ).isoformat()),
    )
    await update.message.reply_text(f"📝 یادداشت #{nid} ذخیره شد.")


@owner_only
async def notes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = run("SELECT * FROM notes ORDER BY id DESC LIMIT 30", fetch=True)
    if not rows:
        await update.message.reply_text("یادداشتی نیست.")
        return
    await update.message.reply_text("\n\n".join(f"#{r['id']}: {r['text']}" for r in rows))


@owner_only
async def delnote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].translate(DIGITS).isdigit():
        await update.message.reply_text("مثال: /delnote 2")
        return
    nid = int(context.args[0].translate(DIGITS))
    run("DELETE FROM notes WHERE id=?", (nid,))
    await update.message.reply_text(f"یادداشت #{nid} حذف شد.")


@owner_only
async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    history.clear()
    await update.message.reply_text("حافظه گفتگو پاک شد.")


# ---------- AI chat ----------
@owner_only
async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not client:
        await update.message.reply_text("ANTHROPIC_API_KEY تنظیم نشده.")
        return
    await update.message.chat.send_action(ChatAction.TYPING)
    history.append({"role": "user", "content": update.message.text})
    del history[:-MAX_MESSAGES]
    while history and history[0]["role"] != "user":
        history.pop(0)
    system = SYSTEM + f"\nاکنون: {datetime.now(TZ):%Y-%m-%d %H:%M} ({TZ.key})"
    try:
        resp = await client.messages.create(
            model=MODEL, max_tokens=1000, system=system, messages=history
        )
        answer = "".join(b.text for b in resp.content if b.type == "text") or "…"
    except Exception:
        log.exception("AI error")
        history.pop()
        await update.message.reply_text("مشکلی در ارتباط با هوش مصنوعی پیش اومد. دوباره امتحان کنید.")
        return
    history.append({"role": "assistant", "content": answer})
    for i in range(0, len(answer), 4000):
        await update.message.reply_text(answer[i : i + 4000])


# ---------- startup ----------
async def post_init(app: Application):
    for r in run("SELECT * FROM reminders WHERE done=0", fetch=True):
        schedule(app.job_queue, r["id"], r["chat_id"], r["text"], datetime.fromisoformat(r["due"]))
    log.info("bot ready")


def main():
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", start),
        ("help", start),
        ("remind", remind),
        ("reminders", reminders),
        ("cancel", cancel),
        ("note", note),
        ("notes", notes),
        ("delnote", delnote),
        ("clear", clear),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    app.run_polling()


if __name__ == "__main__":
    main()
