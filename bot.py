# bot.py — V2
# Personal memory assistant on Telegram, powered by the Google Gemini API.
#
# Features:
#   - Text, image (screenshots) and audio (voice notes) -> Gemini reply
#   - AUTOMATIC task/appointment extraction from text, audio OR image,
#     as structured JSON (description, date/time, priority, difficulty)
#   - Stores everything in SQLite (file reminders.db, created automatically)
#   - Schedules a reminder 2h BEFORE each appointment (via JobQueue)
#   - On restart, re-schedules pending reminders from the database
#   - Commands /tasks (list pending) and /done N (complete a task)
#
# IMPORTANT — install with the job-queue extra, otherwise app.job_queue is None:
#     pip install "python-telegram-bot[job-queue]" google-generativeai python-dotenv
#
# Credentials are read from a .env file (see .env.example). Never commit .env.
#
# Timezone fixed to America/Sao_Paulo so reminders fire at the right moment.

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo  # built into Python 3.9+ (no pip install)

import google.generativeai as genai
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# Load the .env file (kept out of version control — see .env.example).
load_dotenv()

# Credentials come from environment variables, never hardcoded.
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
    raise RuntimeError(
        "Missing credentials. Copy .env.example to .env and fill in "
        "TELEGRAM_TOKEN and GEMINI_API_KEY."
    )

MODEL_NAME = "gemini-flash-latest"
DB_PATH = "reminders.db"
TIMEZONE = ZoneInfo("America/Sao_Paulo")  # change to your own timezone if needed
HOURS_BEFORE = 2  # notify 2h before the appointment

# Prompt for normal image conversation (no task extraction).
PROMPT_IMAGE = (
    "Describe what is in this image clearly. If there is text, transcribe it. "
    "If it contains a question, answer it."
)
PROMPT_AUDIO = (
    "Listen to this audio. Transcribe what was said and, if it is a question "
    "or a request, answer it in a useful and direct way."
)

# Prompt that asks for STRUCTURED JSON OUTPUT to extract tasks.
# We pass "now" so Gemini can resolve relative dates like "tomorrow", "Friday".
PROMPT_TASKS = """
You are an assistant that extracts appointments and tasks from messages
(text, transcribed audio, chat screenshots, notes, messages from a boss).

The current date and time is: {now} (Sao Paulo time).
Use this to resolve relative dates like "tomorrow", "Friday", "next week".

Analyze the content and respond ONLY with valid JSON, with NO text before or
after, and NO code fences. Exact format:
{{
  "tasks": [
    {{
      "description": "short, clear text of the task or appointment",
      "datetime": "YYYY-MM-DD HH:MM" or null if there is no time,
      "priority": "high" | "medium" | "low",
      "difficulty": "high" | "medium" | "low"
    }}
  ]
}}

If you find no tasks, respond exactly with: {{"tasks": []}}
Infer priority from the tone (urgent, "ASAP" = high) and difficulty from
the nature of the task.
"""

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel(MODEL_NAME)


# =========================================================
# DATABASE (SQLite)
# The reminders.db file is created on its own on first run.
# =========================================================
def init_db() -> None:
    """Create the file and table if they don't exist yet. Safe to call always."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reminders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id     INTEGER NOT NULL,
            description TEXT    NOT NULL,
            datetime    TEXT    NOT NULL,   -- 'YYYY-MM-DD HH:MM' of the appointment
            priority    TEXT,
            difficulty  TEXT,
            notified    INTEGER DEFAULT 0   -- 0 = pending, 1 = notified/completed
        )
    """)
    conn.commit()
    conn.close()


def save_reminder(chat_id, description, dt, priority, difficulty) -> int:
    """Insert a reminder and return the created id."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO reminders (chat_id, description, datetime, priority, difficulty) "
        "VALUES (?, ?, ?, ?, ?)",
        (chat_id, description, dt, priority, difficulty),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def mark_notified(reminder_id: int) -> None:
    """Mark the reminder as fired so it isn't re-scheduled on the next boot."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE reminders SET notified = 1 WHERE id = ?", (reminder_id,))
    conn.commit()
    conn.close()


def get_pending():
    """Return reminders not yet notified (to re-schedule at startup)."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, chat_id, description, datetime FROM reminders WHERE notified = 0"
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def list_tasks():
    """Return all tasks not yet completed, for the /tasks command."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, description, datetime, priority, difficulty "
        "FROM reminders WHERE notified = 0"
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def complete_task(reminder_id: int) -> bool:
    """Mark a task as completed. Returns False if the id doesn't exist."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "UPDATE reminders SET notified = 1 WHERE id = ? AND notified = 0",
        (reminder_id,),
    )
    affected = cur.rowcount  # 1 if updated, 0 if id didn't exist / already done
    conn.commit()
    conn.close()
    return affected > 0


# =========================================================
# GEMINI (calls run in a thread so they don't block the async loop)
# =========================================================
async def generate_gemini_reply(content) -> str:
    try:
        response = await asyncio.to_thread(model.generate_content, content)
        return response.text
    except Exception as e:
        logger.error(f"Error calling Gemini: {e}")
        return "⚠️ Something went wrong talking to the AI. Please try again shortly."


def clean_json(text: str) -> str:
    """Strip code fences like ```json that the model sometimes adds."""
    return text.replace("```json", "").replace("```", "").strip()


# =========================================================
# REMINDER SCHEDULING
# =========================================================
async def send_reminder(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback fired by the JobQueue at reminder time (2h before)."""
    data = context.job.data
    text = (
        f"⏰ Reminder: \"{data['description']}\"\n"
        f"It's in {HOURS_BEFORE}h (at {data['appointment_time']})."
    )
    await context.bot.send_message(chat_id=data["chat_id"], text=text)
    mark_notified(data["id"])


def schedule_job(job_queue, reminder_id, chat_id, description, datetime_str) -> bool:
    """
    Compute 'appointment time - 2h' and schedule a run_once at that instant.
    Returns False if the reminder time has already passed (no scheduling).
    """
    dt_appointment = datetime.strptime(datetime_str, "%Y-%m-%d %H:%M").replace(
        tzinfo=TIMEZONE
    )
    dt_reminder = dt_appointment - timedelta(hours=HOURS_BEFORE)

    # If the moment to notify has already passed, there's no point scheduling.
    if dt_reminder <= datetime.now(TIMEZONE):
        return False

    job_queue.run_once(
        send_reminder,
        when=dt_reminder,  # timezone-aware datetime -> fires at the exact moment
        data={
            "id": reminder_id,
            "chat_id": chat_id,
            "description": description,
            "appointment_time": dt_appointment.strftime("%m/%d %H:%M"),
        },
        name=f"reminder_{reminder_id}",
    )
    return True


# =========================================================
# SHARED TASK-EXTRACTION LOGIC
# Used by image, audio AND text. Receives the "content" already
# ready for Gemini (raw text, or a [file] list) and handles
# extracting, saving, scheduling and replying.
# =========================================================
async def process_tasks(update, context, content_for_gemini) -> bool:
    """
    Try to extract tasks. Returns True if it found and processed tasks,
    or False if no JSON came back / there were no tasks (then the caller
    treats it as a normal conversation).
    """
    now_str = datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M (%A)")
    prompt = PROMPT_TASKS.format(now=now_str)

    # Build the input: raw text becomes [prompt, text];
    # a [file] list gets the prompt prepended.
    if isinstance(content_for_gemini, list):
        payload = [prompt] + content_for_gemini
    else:
        payload = [prompt, content_for_gemini]

    raw = await generate_gemini_reply(payload)

    try:
        data = json.loads(clean_json(raw))
        tasks = data.get("tasks", [])
    except json.JSONDecodeError:
        return False  # no JSON -> caller treats it as a normal conversation

    if not tasks:
        return False  # no tasks found

    # sort by priority (high first)
    order = {"high": 0, "medium": 1, "low": 2}
    tasks.sort(key=lambda t: order.get(t.get("priority", "low"), 3))

    lines = ["📋 Here's what I found:\n"]
    scheduled = 0
    for t in tasks:
        desc = t.get("description", "(no description)")
        prio = t.get("priority", "?")
        diff = t.get("difficulty", "?")
        when = t.get("datetime")

        line = f"• {desc}\n   Priority: {prio} | Difficulty: {diff}"
        if when:
            rid = save_reminder(update.effective_chat.id, desc, when, prio, diff)
            ok = schedule_job(
                context.application.job_queue,
                rid, update.effective_chat.id, desc, when,
            )
            if ok:
                line += f"\n   🗓️ {when} — Reminder 2h before ✅"
                scheduled += 1
            else:
                line += f"\n   🗓️ {when} — (Already past reminder time)"
        lines.append(line)

    lines.append(f"\nReminders scheduled: {scheduled}")
    await update.message.reply_text("\n".join(lines))
    return True


# =========================================================
# HANDLERS
# =========================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Hi! I'm your memory assistant. 🧠\n\n"
        "• Plain text, audio or photo — I'll reply\n"
        "• Any message with tasks or appointments — I'll extract them, "
        "sort by priority and notify you 2h before each appointment.\n\n"
        "Commands:\n"
        "/tasks — see what's pending\n"
        "/done N — complete a task (e.g. /done 3)\n\n"
        "Go ahead!"
    )


# ---- /tasks — list everything pending, sorted by priority ----
async def cmd_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tasks = list_tasks()

    if not tasks:
        await update.message.reply_text("✅ Nothing pending! You're all caught up.")
        return

    # sort: high priority first; no-date items go to the end
    order = {"high": 0, "medium": 1, "low": 2}
    tasks.sort(
        key=lambda t: (
            order.get(t[3], 3),          # t[3] = priority
            t[2] or "9999-12-31 23:59",  # t[2] = datetime
        )
    )

    lines = ["📋 Your pending tasks:\n"]
    for rid, desc, dt, prio, diff in tasks:
        emoji = {"high": "🔴", "medium": "🟡", "low": "🟢"}.get(prio, "⚪")
        line = f"{emoji} [#{rid}] {desc}"
        details = []
        if dt:
            details.append(f"🗓️ {dt}")
        if diff:
            details.append(f"difficulty: {diff}")
        if details:
            line += "\n   " + " | ".join(details)
        lines.append(line)

    lines.append("\nTo complete one, send: /done NUMBER  (e.g. /done 3)")
    await update.message.reply_text("\n".join(lines))


# ---- /done NUMBER — mark a task as completed ----
async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text(
            "Use it like this: /done NUMBER\nSee the numbers with /tasks."
        )
        return

    try:
        reminder_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("The number must be valid. E.g. /done 3")
        return

    if complete_task(reminder_id):
        # Also cancel the scheduled reminder if it hasn't fired yet.
        jobs = context.application.job_queue.get_jobs_by_name(f"reminder_{reminder_id}")
        for job in jobs:
            job.schedule_removal()
        await update.message.reply_text(f"✅ Task #{reminder_id} completed!")
    else:
        await update.message.reply_text(
            f"I couldn't find a pending task with number {reminder_id}."
        )


# ---- TEXT ----
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )
    text = update.message.text

    # try to extract tasks; if none, reply as a normal conversation
    found = await process_tasks(update, context, text)
    if not found:
        reply = await generate_gemini_reply(text)
        await update.message.reply_text(reply)


# ---- IMAGE ----
async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )
    tmp_path = None
    try:
        # 1) download the highest resolution of the photo to a temp file
        photo = update.message.photo[-1]
        telegram_file = await photo.get_file()
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp_path = tmp.name
        await telegram_file.download_to_drive(tmp_path)

        # 2) read the image bytes and send them INLINE to Gemini
        #    (same path the text uses — avoids upload_file auth issues)
        with open(tmp_path, "rb") as f:
            image_bytes = f.read()
        gemini_image = {"mime_type": "image/jpeg", "data": image_bytes}

        # 3) try to extract tasks; if none, treat it as a normal image
        found = await process_tasks(update, context, [gemini_image])
        if not found:
            reply = await generate_gemini_reply([PROMPT_IMAGE, gemini_image])
            await update.message.reply_text(reply)

    except Exception as e:
        logger.error(f"Error in image flow: {e}")
        await update.message.reply_text("⚠️ I couldn't process that image.")
    finally:
        # cleanup: delete the temp file from disk
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


# ---- AUDIO ----
async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action=ChatAction.TYPING
    )
    tmp_path = None
    try:
        # 'voice' = recorded in the app; 'audio' = audio file that was sent
        audio_obj = update.message.voice or update.message.audio
        telegram_file = await audio_obj.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = tmp.name
        await telegram_file.download_to_drive(tmp_path)

        # read the audio bytes and send them INLINE to Gemini
        with open(tmp_path, "rb") as f:
            audio_bytes = f.read()
        gemini_audio = {"mime_type": "audio/ogg", "data": audio_bytes}

        # try to extract tasks from the audio; if none, reply normally
        found = await process_tasks(update, context, [gemini_audio])
        if not found:
            reply = await generate_gemini_reply([PROMPT_AUDIO, gemini_audio])
            await update.message.reply_text(reply)

    except Exception as e:
        logger.error(f"Error in audio flow: {e}")
        await update.message.reply_text("⚠️ I couldn't process that audio.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


# =========================================================
# STARTUP — re-schedule pending reminders saved in the database
# (runs automatically when the bot starts, via post_init)
# =========================================================
async def reschedule_pending(app: Application) -> None:
    init_db()
    pending = get_pending()
    rescheduled = 0
    for rid, chat_id, description, dt in pending:
        if schedule_job(app.job_queue, rid, chat_id, description, dt):
            rescheduled += 1
        else:
            # time passed while the bot was off: mark as notified
            mark_notified(rid)
    logger.info(f"Reminders re-scheduled from the database: {rescheduled}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch errors so they don't dump a huge traceback and crash the flow.

    Network hiccups (timeouts) are common and harmless — we log them briefly
    and, when possible, let the user know something went wrong.
    """
    err = context.error
    logger.warning(f"Handled error: {type(err).__name__}: {err}")

    # If the error is tied to a specific chat, send a short, friendly note.
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Network was slow just now. Please send that again."
            )
        except Exception:
            pass  # if even this fails, just stay quiet


def main() -> None:
    init_db()  # make sure the database exists before anything else

    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        # More generous network timeouts — avoids the TimedOut errors on
        # slower or unstable connections.
        .get_updates_read_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .connect_timeout(30)
        .pool_timeout(30)
        .post_init(reschedule_pending)  # run the re-scheduling at startup
        .build()
    )

    # Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("tasks", cmd_tasks))
    app.add_handler(CommandHandler("done", cmd_done))

    # Media (register BEFORE text to avoid conflicts)
    app.add_handler(MessageHandler(filters.PHOTO, handle_image))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_audio))

    # Text (except commands)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # Global error handler — keeps timeouts from dumping tracebacks
    app.add_error_handler(error_handler)

    logger.info("Bot started. Waiting for messages...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
