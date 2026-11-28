#!/bin/sh
# Container entrypoint: starts the bgutil PO token provider next to the bot, then runs the bot.
#
# The provider is an HTTP server on 127.0.0.1 that yt-dlp's bgutil plugin asks for YouTube PO
# tokens (see POT_PROVIDER_URL in the README). The bot also works without it, so a provider that
# can't start or that dies never stops the container: it is restarted in the background, and the
# bot is started whether or not it answered in time.
#
# With arguments (for example in CI) they are run instead of the bot: docker-entrypoint.sh CMD...

POT_DIR="${POT_DIR:-/opt/bgutil-pot}"
POT_START_TIMEOUT="${POT_START_TIMEOUT:-45}"  # seconds to wait for the first answer
POT_MAX_HEAP_MB="${POT_MAX_HEAP_MB:-96}"      # V8 heap cap: keeps the server small on a 512 MB dyno

log() {
    echo "[entrypoint] $*" >&2
}

# Port of a local POT_PROVIDER_URL (http://127.0.0.1:PORT or http://localhost:PORT); empty if the
# provider is disabled or runs somewhere else, in which case there is nothing to start here.
local_provider_port() {
    case "${POT_PROVIDER_URL:-}" in
        http://127.0.0.1 | http://localhost) echo 4416 ;;
        http://127.0.0.1:* | http://localhost:*)
            port="${POT_PROVIDER_URL##*:}"
            port="${port%%/*}"
            case "$port" in
                '' | *[!0-9]*) ;;
                *) echo "$port" ;;
            esac
            ;;
    esac
}

# Runs the server and restarts it when it exits, waiting longer after each quick failure.
supervise_provider() {
    port="$1"
    delay=5
    while :; do
        started=$(date +%s)
        node --max-old-space-size="$POT_MAX_HEAP_MB" "$POT_DIR/build/main.js" \
            --host 127.0.0.1 --port "$port"
        status=$?
        if [ $(($(date +%s) - started)) -ge 60 ]; then
            delay=5
        elif [ "$delay" -lt 300 ]; then
            delay=$((delay * 2))
        fi
        log "PO token provider exited with status $status; restarting in ${delay}s"
        sleep "$delay"
    done
}

wait_for_provider() {
    python - "http://127.0.0.1:$1/ping" "$POT_START_TIMEOUT" <<'EOF'
import sys
import time
import urllib.request

url, timeout = sys.argv[1], float(sys.argv[2])
deadline = time.monotonic() + timeout
while time.monotonic() < deadline:
    try:
        urllib.request.urlopen(url, timeout=1).close()
    except OSError:
        time.sleep(0.5)
    else:
        sys.exit(0)
sys.exit(1)
EOF
}

port="$(local_provider_port)"
if [ -z "$port" ]; then
    log "No local PO token provider to start (POT_PROVIDER_URL=${POT_PROVIDER_URL:-<empty>})"
elif [ ! -f "$POT_DIR/build/main.js" ] || ! command -v node >/dev/null 2>&1; then
    log "WARNING: PO token provider not installed in $POT_DIR; starting without it"
else
    supervise_provider "$port" &
    if wait_for_provider "$port"; then
        log "PO token provider is up on 127.0.0.1:$port"
    else
        log "WARNING: PO token provider did not answer within ${POT_START_TIMEOUT}s; starting the bot anyway"
    fi
fi

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
exec python -m noteblock
