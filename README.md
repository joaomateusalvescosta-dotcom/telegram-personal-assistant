# Telegram Personal Assistant

A small personal assistant that lives in Telegram and uses Google's Gemini as
its brain. You send it a text, a voice note, or a screenshot, and it figures
out if there's a task or appointment in there. If there is, it saves it and
pings you two hours before the appointment.

I built this for a family member who works on a locked-down machine and can't
install desktop apps, but always has Telegram open on their phone. Telegram
turned out to be the perfect interface: nothing to install, works on web and
mobile, and the bot does all the heavy lifting on a separate machine.

## What it does

- **Text, audio and images all work the same way.** Type it, say it, or send a
  screenshot of your boss's message — the bot tries to pull tasks out of any of
  them.
- **Automatic task extraction.** Instead of asking Gemini to just "describe"
  something, it asks for structured JSON (description, date/time, priority,
  difficulty). That's what makes the rest possible.
- **Reminders 2h before.** Anything with a date and time gets a reminder
  scheduled automatically.
- **It remembers across restarts.** Tasks live in a SQLite file, and the bot
  re-schedules pending reminders every time it starts up.
- **Two commands:** `/tasks` lists what's pending (sorted by priority), and
  `/done N` marks a task as finished.

## Stack

- Python (async/await)
- [python-telegram-bot](https://python-telegram-bot.org/) 20+ for the Telegram side
- Google Gemini (`gemini-flash-latest`) for understanding text, audio and images
- SQLite for storage — no database server to set up, it's just a file
- The library's built-in JobQueue for scheduling the reminders

## Setup

You'll need two keys: a Telegram bot token and a Gemini API key.

1. **Telegram token** — message [@BotFather](https://t.me/BotFather), send
   `/newbot`, and follow the prompts. It hands you a token at the end.
2. **Gemini key** — grab one at
   [aistudio.google.com/apikey](https://aistudio.google.com/apikey).

Then:

```bash
# clone and enter the project
git clone <your-repo-url>
cd telegram-personal-assistant

# install dependencies
pip install -r requirements.txt

# set up your credentials
cp .env.example .env
# open .env and paste your two keys
```

Run it:

```bash
python bot.py
```

The SQLite file (`reminders.db`) is created on the first run — you don't have to
set up anything.

## Configuration

A few things at the top of `bot.py` you might want to change:

- `MODEL_NAME` — which Gemini model to use. It's set to `gemini-flash-latest`,
  an alias that always points to the newest Flash model, so you don't have to
  keep updating it as Google retires older versions. If you'd rather pin a
  specific version, check the
  [current model list](https://ai.google.dev/gemini-api/docs/models) and put an
  exact name here instead.
- `TIMEZONE` — set to `America/Sao_Paulo`. Change it to yours, otherwise the
  "2 hours before" math will be off.
- `HOURS_BEFORE` — how far ahead of the appointment to remind you. Handy to set
  to a small number while testing so you don't have to wait around.

## How it's put together

The flow is the same for every kind of message:

1. Message comes in (text, audio or photo).
2. For audio and images, the file is downloaded and its bytes are sent inline to
   Gemini. (I originally used the `upload_file` API here, but it kept throwing
   auth errors on my key while plain text worked fine — sending the raw bytes
   the same way text goes through fixed it.)
3. Gemini gets asked for tasks as JSON. If it finds any, they're saved and
   reminders get scheduled. If not, the bot just answers normally.
4. The reminder fires as a plain Telegram message at the scheduled time.

One thing worth knowing: the JobQueue keeps its scheduled jobs in memory, so if
the process restarts, those jobs are gone. SQLite holds the actual data, and a
startup routine reads it back and re-schedules everything that hasn't fired yet.
Without that, a saved reminder would silently never go off after a restart.

## Notes and limitations

- The bot is currently open — anyone who finds it can use it and burn through
  your Gemini quota. Locking it to a specific chat ID is the obvious next step.
- Relative dates ("tomorrow", "next Friday") are resolved by feeding Gemini the
  current date in the prompt. It's usually right, but genuinely ambiguous phrases
  can trip it up.
- Every message makes a task-extraction call before falling back to a normal
  reply, so a plain "hi" costs one extra API call. Fine for personal use; worth
  rethinking if you scale it up.

## License

MIT — do whatever you want with it.
