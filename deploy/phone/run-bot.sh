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

# DNS: proot-distro's default resolv.conf lists only Google's servers, and one dead resolver
# stalls every lookup. Rewrite it on each start (proot-distro may regenerate it on login), with a
# short timeout and rotation so a slow server is skipped. The LAN gateway, when it can be read
# from /proc/net/route, goes last as a local fallback.
gateway_ip() {
    local hex
    hex=$(awk '$2 == "00000000" && $8 == "00000000" { print $3; exit }' /proc/net/route 2>/dev/null)
    [ "${#hex}" -eq 8 ] || return 0
    printf '%d.%d.%d.%d
' "0x${hex:6:2}" "0x${hex:4:2}" "0x${hex:2:2}" "0x${hex:0:2}"
}
write_resolv() {
    local gw tmp=/etc/resolv.conf.noteblock
    gw=$(gateway_ip)
    {
        echo "nameserver 1.1.1.1"
        echo "nameserver 8.8.8.8"
        echo "nameserver 9.9.9.9"
        case "$gw" in
            "" | 0.0.0.0 | 127.* | 1.1.1.1 | 8.8.8.8 | 9.9.9.9) ;;
            *) echo "nameserver $gw" ;;
        esac
        echo "options timeout:2 attempts:2 rotate"
    } >"$tmp" && mv -f "$tmp" /etc/resolv.conf
}
write_resolv || echo "run-bot: could not write /etc/resolv.conf (continuing)" >&2

export PATH="/usr/local/bin:$PATH" # deno, used by yt-dlp
export PYTHONUNBUFFERED=1

mkdir -p .run
echo $$ >.run/bot.pid
exec .venv/bin/python -m noteblock
