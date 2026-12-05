#!/bin/bash
# Runs the bot inside the Debian proot (started by the Termux service "noteblock").
# exec: python replaces this shell, so the PID in .run/bot.pid is the bot's own PID and a signal
# sent to the service reaches it. When proot itself is killed, proot's kill-on-exit takes the bot
# and its yt-dlp/ffmpeg children down with it.
APP="${NOTEBLOCK_DIR:-/root/NoteBlock}"

cd "$APP" || { echo "run-bot: $APP does not exist; run bootstrap.sh again" >&2; exit 1; }
if [ ! -x .venv/bin/python ]; then
    echo "run-bot: $APP/.venv is missing; run bootstrap.sh again" >&2
    exit 1
fi

export PATH="/usr/local/bin:$PATH" # deno, used by yt-dlp
export PYTHONUNBUFFERED=1

mkdir -p .run
echo $$ >.run/bot.pid
exec .venv/bin/python -m noteblock
