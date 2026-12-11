"""Dosteman: a personal Telegram assistant (secretary + all-round AI helper)."""
import functools
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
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
AI_KEY = os.getenv("OPENROUTER_API_KEY", "")
AI_MODEL = os.getenv("AI_MODEL", "openai/gpt-4o-mini")
AI_URL = "https://openrouter.ai/api/v1/chat/completions"
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Tehran"))
DB_PATH = os.getenv("DB_PATH", "assistant.db")

# ---- TTS / subscription settings ----
OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
TTS_MODEL = os.getenv("TTS_MODEL", "gpt-4o-mini-tts")
TTS_URL = "https://api.openai.com/v1/audio/speech"
TTS_VOICES = ["alloy", "ash", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer"]
FREE_CHARS = int(os.getenv("FREE_CHARS", "1000"))  # سهمیه رایگان (یک‌بار برای هر کاربر)
PLAN_CHARS = int(os.getenv("PLAN_CHARS", "100000"))  # سهمیه ماهانه مشترکین
MAX_TEXT = int(os.getenv("MAX_TEXT", "2000"))  # حداکثر طول هر درخواست
SUPPORT = os.getenv("SUPPORT_CONTACT", "ادمین")

# کانال: @username یا آیدی عددی مثل -1001234567890 (ربات باید ادمین کانال باشد)
_ch = os.getenv("CHANNEL_ID", "").strip()
CHANNEL_ID = int(_ch) if _ch.lstrip("-").isdigit() else _ch

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dosteman")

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
    "انتشار در کانال:\n"
    "/post 18:30 متن پست\n"
    "/post 2h متن پست\n"
    "/post 2026-12-01 20:00 متن پست\n"
    "/posts لیست پست‌های زمان‌بندی‌شده\n"
    "/cancelpost 2 حذف پست شماره ۲\n\n"
    "مدیریت اشتراک:\n"
    "/grant 123456 30 فعال‌سازی/تمدید اشتراک (روز)\n"
    "/revoke 123456 لغو اشتراک\n"
    "/stats آمار کاربران\n\n"
    "/ai سؤال  گفتگو با هوش مصنوعی\n"
    "هر پیام متنی معمولی به صدا تبدیل می‌شود.\n"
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
        "CREATE TABLE IF NOT EXISTS users("
        "id INTEGER PRIMARY KEY, name TEXT, voice TEXT NOT NULL DEFAULT 'nova', "
        "free_used INTEGER NOT NULL DEFAULT 0, plan_until TEXT, "
        "month TEXT, month_used INTEGER NOT NULL DEFAULT 0)"
    )
    run(
        "CREATE TABLE IF NOT EXISTS notes("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, created TEXT NOT NULL)"
    )
    run(
        "CREATE TABLE IF NOT EXISTS reminders("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, "
        "text TEXT NOT NULL, due TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)"
    )
    # done: 0 = در انتظار، 1 = منتشر/حذف شد، 2 = ناموفق
    run(
        "CREATE TABLE IF NOT EXISTS posts("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, "
        "due TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0)"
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


def parse_post(raw: str):
    """برمی‌گرداند (زمان، متن). متن با خط‌های جدیدش حفظ می‌شود."""
    raw = raw.translate(DIGITS)
    parts = raw.split(None, 3)
    if len(parts) >= 4 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[1]):
        try:
            due = datetime.strptime(f"{parts[1]} {parts[2]}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        except ValueError:
            return None, None
        return due, parts[3].strip()
    parts = raw.split(None, 2)
    if len(parts) < 3:
        return None, None
    return parse_when(parts[1]), parts[2].strip()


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


async def fire_post(context: ContextTypes.DEFAULT_TYPE):
    d = context.job.data
    try:
        await context.bot.send_message(CHANNEL_ID, d["text"])
        run("UPDATE posts SET done=1 WHERE id=?", (d["id"],))
        await context.bot.send_message(OWNER_ID, f"📣 پست #{d['id']} در کانال منتشر شد.")
    except Exception as e:
        log.exception("post failed")
        run("UPDATE posts SET done=2 WHERE id=?", (d["id"],))
        await context.bot.send_message(
            OWNER_ID,
            f"❌ انتشار پست #{d['id']} ناموفق بود: {e}\n"
            "بررسی کنید ربات ادمین کانال باشد و CHANNEL_ID درست باشد.",
        )


def schedule_post(job_queue, pid: int, text: str, due: datetime):
    delay = max(3.0, (due - datetime.now(TZ)).total_seconds())
    job_queue.run_once(
        fire_post,
        when=delay,
        data={"id": pid, "text": text},
        name=f"post-{pid}",
    )


# ---------- commands ----------
@owner_only
@owner_only
async def start_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
async def post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not CHANNEL_ID:
        await update.message.reply_text(
            "متغیر CHANNEL_ID تنظیم نشده. در Railway مقدارش را بگذارید (مثلاً @mychannel) "
            "و ربات را ادمین کانال کنید."
        )
        return
    due, body = parse_post(update.message.text)
    if not due or not body:
        await update.message.reply_text(
            "مثال:\n/post 18:30 متن پست\n/post 2h متن پست\n/post 2026-12-01 20:00 متن پست"
        )
        return
    if due <= datetime.now(TZ):
        await update.message.reply_text("این زمان گذشته است.")
        return
    pid = run("INSERT INTO posts(text, due) VALUES (?,?)", (body, due.isoformat()))
    schedule_post(context.job_queue, pid, body, due)
    await update.message.reply_text(f"📅 پست #{pid} برای {due:%Y-%m-%d %H:%M} زمان‌بندی شد.")


@owner_only
async def posts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = run("SELECT * FROM posts WHERE done=0 ORDER BY due", fetch=True)
    if not rows:
        await update.message.reply_text("پست زمان‌بندی‌شده‌ای نیست.")
        return
    lines = []
    for r in rows:
        preview = r["text"][:40].replace("\n", " ")
        lines.append(f"#{r['id']} | {datetime.fromisoformat(r['due']):%m-%d %H:%M} | {preview}")
    await update.message.reply_text("\n".join(lines))


@owner_only
async def cancelpost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].translate(DIGITS).isdigit():
        await update.message.reply_text("مثال: /cancelpost 2")
        return
    pid = int(context.args[0].translate(DIGITS))
    run("UPDATE posts SET done=1 WHERE id=?", (pid,))
    for job in context.job_queue.get_jobs_by_name(f"post-{pid}"):
        job.schedule_removal()
    await update.message.reply_text(f"پست #{pid} حذف شد.")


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



admin_only = owner_only  # فقط مالک (OWNER_ID) ادمین است


# ---------- users / subscription ----------
def get_user(user) -> dict:
    run("INSERT OR IGNORE INTO users(id, name) VALUES(?, ?)", (user.id, user.full_name))
    u = dict(run("SELECT * FROM users WHERE id=?", (user.id,), fetch=True)[0])
    cur = datetime.now(TZ).strftime("%Y-%m")
    if u["month"] != cur:  # ریست سهمیه ماهانه
        run("UPDATE users SET month=?, month_used=0 WHERE id=?", (cur, user.id))
        u["month"], u["month_used"] = cur, 0
    return u


def is_active(u: dict) -> bool:
    return bool(u["plan_until"]) and datetime.fromisoformat(u["plan_until"]) > datetime.now(TZ)


def remaining(u: dict) -> int:
    if is_active(u):
        return max(0, PLAN_CHARS - u["month_used"])
    return max(0, FREE_CHARS - u["free_used"])


def consume(u: dict, n: int):
    if is_active(u):
        run("UPDATE users SET month_used=month_used+? WHERE id=?", (n, u["id"]))
    else:
        run("UPDATE users SET free_used=free_used+? WHERE id=?", (n, u["id"]))


async def synth(text: str, voice: str) -> bytes:
    async with httpx.AsyncClient(timeout=120) as http:
        r = await http.post(
            TTS_URL,
            headers={"Authorization": f"Bearer {OPENAI_KEY}"},
            json={"model": TTS_MODEL, "voice": voice, "input": text, "response_format": "opus"},
        )
        r.raise_for_status()
        return r.content


async def tts_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = get_user(update.effective_user)
    await update.message.reply_text(
        "سلام! متن بفرستید تا به صدا تبدیل کنم.\n\n"
        "/account وضعیت اشتراک و سهمیه\n"
        "/voice انتخاب صدا\n"
        "/plans پلن‌ها و خرید اشتراک\n\n"
        f"سهمیه رایگان شما: {FREE_CHARS} کاراکتر."
    )


async def account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = get_user(update.effective_user)
    if is_active(u):
        until = datetime.fromisoformat(u["plan_until"]).strftime("%Y-%m-%d")
        msg = f"اشتراک فعال تا {until}\nباقی‌مانده این ماه: {remaining(u)} از {PLAN_CHARS} کاراکتر"
    else:
        msg = f"اشتراک ندارید.\nسهمیه رایگان باقی‌مانده: {remaining(u)} کاراکتر\nبرای خرید: /plans"
    await update.message.reply_text(msg + f"\nصدای فعلی: {u['voice']}\nشناسه شما: {u['id']}")


async def plans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"پلن ماهانه: {PLAN_CHARS} کاراکتر در ماه، به مدت ۳۰ روز.\n"
        f"برای خرید با {SUPPORT} تماس بگیرید و شناسه عددی خود را بفرستید: {update.effective_user.id}"
    )


async def voice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    get_user(update.effective_user)
    if not context.args or context.args[0] not in TTS_VOICES:
        await update.message.reply_text("صداهای موجود: " + ", ".join(TTS_VOICES) + "\nمثال: /voice onyx")
        return
    run("UPDATE users SET voice=? WHERE id=?", (context.args[0], update.effective_user.id))
    await update.message.reply_text(f"صدا روی {context.args[0]} تنظیم شد.")


async def speak(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    u = get_user(user)
    text = update.message.text.strip()
    if not OPENAI_KEY:
        await update.message.reply_text("سرویس موقتاً در دسترس نیست.")
        log.error("OPENAI_API_KEY not set")
        return
    if len(text) > MAX_TEXT:
        await update.message.reply_text(f"متن بلند است؛ حداکثر {MAX_TEXT} کاراکتر در هر پیام.")
        return
    owner = user.id == OWNER_ID
    if not owner and len(text) > remaining(u):
        await update.message.reply_text("سهمیه شما کافی نیست. برای خرید یا تمدید: /plans")
        return
    await update.message.chat.send_action(ChatAction.RECORD_VOICE)
    try:
        audio = await synth(text, u["voice"])
    except Exception:
        log.exception("TTS error")
        await update.message.reply_text("تبدیل به صدا ناموفق بود. دوباره امتحان کنید.")
        return
    if not owner:
        consume(u, len(text))
    await update.message.reply_voice(audio)


@admin_only
async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid, days = int(context.args[0]), int(context.args[1]) if len(context.args) > 1 else 30
    except (IndexError, ValueError):
        await update.message.reply_text("استفاده: /grant <user_id> [days=30]")
        return
    run("INSERT OR IGNORE INTO users(id, name) VALUES(?, '')", (uid,))
    row = run("SELECT plan_until FROM users WHERE id=?", (uid,), fetch=True)[0]
    now = datetime.now(TZ)
    base = now
    if row["plan_until"] and datetime.fromisoformat(row["plan_until"]) > now:
        base = datetime.fromisoformat(row["plan_until"])  # تمدید از انتهای اشتراک فعلی
    until = base + timedelta(days=days)
    run("UPDATE users SET plan_until=? WHERE id=?", (until.isoformat(), uid))
    await update.message.reply_text(f"اشتراک {uid} تا {until:%Y-%m-%d} فعال شد.")
    try:
        await context.bot.send_message(uid, f"اشتراک شما تا {until:%Y-%m-%d} فعال شد.")
    except Exception:
        pass


@admin_only
async def revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        uid = int(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("استفاده: /revoke <user_id>")
        return
    run("UPDATE users SET plan_until=NULL WHERE id=?", (uid,))
    await update.message.reply_text(f"اشتراک {uid} لغو شد.")


@admin_only
async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TZ).isoformat()
    total = run("SELECT COUNT(*) c FROM users", fetch=True)[0]["c"]
    subs = run("SELECT COUNT(*) c FROM users WHERE plan_until > ?", (now,), fetch=True)[0]["c"]
    await update.message.reply_text(f"کاربران: {total}\nمشترکین فعال: {subs}")


# ---------- AI chat (OpenRouter) ----------
async def ask_ai(messages: list[dict], system: str) -> str:
    payload = {
        "model": AI_MODEL,
        "max_tokens": 1000,
        "messages": [{"role": "system", "content": system}] + messages,
    }
    async with httpx.AsyncClient(timeout=60) as http:
        r = await http.post(
            AI_URL,
            headers={"Authorization": f"Bearer {AI_KEY}"},
            json=payload,
        )
        r.raise_for_status()
        data = r.json()
    return data["choices"][0]["message"]["content"] or "…"


@owner_only
async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not AI_KEY:
        await update.message.reply_text("OPENROUTER_API_KEY تنظیم نشده.")
        return
    await update.message.chat.send_action(ChatAction.TYPING)
    prompt = " ".join(context.args)
    if not prompt:
        await update.message.reply_text("استفاده: /ai سؤال شما")
        return
    history.append({"role": "user", "content": prompt})
    del history[:-MAX_MESSAGES]
    while history and history[0]["role"] != "user":
        history.pop(0)
    system = SYSTEM + f"\nاکنون: {datetime.now(TZ):%Y-%m-%d %H:%M} ({TZ.key})"
    try:
        answer = await ask_ai(history, system)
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
    for p in run("SELECT * FROM posts WHERE done=0", fetch=True):
        schedule_post(app.job_queue, p["id"], p["text"], datetime.fromisoformat(p["due"]))
    log.info("bot ready")


def main():
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", tts_start),
        ("help", start_owner),
        ("account", account),
        ("plans", plans),
        ("voice", voice_cmd),
        ("grant", grant),
        ("revoke", revoke),
        ("stats", stats),
        ("ai", chat),
        ("remind", remind),
        ("reminders", reminders),
        ("cancel", cancel),
        ("post", post),
        ("posts", posts),
        ("cancelpost", cancelpost),
        ("note", note),
        ("notes", notes),
        ("delnote", delnote),
        ("clear", clear),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, speak))
    app.run_polling()


if __name__ == "__main__":
    main()