#!/bin/bash
# One update cycle, run inside the Debian proot (by `noteblock update` / the updater service).
#
# Fetches the "production" branch (which the GitHub Actions deploy job moves after manual
# approval) and, when it differs from the checked-out commit, hard-resets to it and reinstalls
# the Python requirements if requirements.txt changed. It never restarts anything: the Termux
# side does that when this script exits with status 10.
#
# Exit status: 0 = already up to date (or nothing published yet), 10 = updated (restart the bot),
#              1 = error (fetch/pip failed; the previous commit is restored after a pip failure).
#
# Only tracked files are touched: .env, cookie files, .venv and .run are git-ignored and survive
# `git reset --hard`. There is deliberately no `git clean` anywhere.
#
# Test hooks: NOTEBLOCK_DIR, NOTEBLOCK_VENV, UPDATE_BRANCH, UPDATE_REMOTE.
set -u

APP="${NOTEBLOCK_DIR:-/root/NoteBlock}"
BRANCH="${UPDATE_BRANCH:-production}"
REMOTE="${UPDATE_REMOTE:-origin}"
VENV="${NOTEBLOCK_VENV:-$APP/.venv}"
export GIT_TERMINAL_PROMPT=0 LC_ALL=C

log() { printf '%s [update] %s\n' "$(date '+%F %T')" "$*"; }

cd "$APP" 2>/dev/null || {
    log "ERROR: $APP does not exist"
    exit 1
}

# One update at a time (the service loop and `noteblock update` can overlap).
if command -v flock >/dev/null 2>&1; then
    exec 9>"$(git rev-parse --git-dir)/noteblock-update.lock"
    flock -n 9 || {
        log "another update is running; skipping"
        exit 0
    }
fi

if ! out=$(timeout 120 git fetch --quiet "$REMOTE" "+refs/heads/$BRANCH:refs/remotes/$REMOTE/$BRANCH" 2>&1); then
    if grep -qi "couldn't find remote ref" <<<"$out"; then
        log "branch $BRANCH is not published yet; nothing to do"
        exit 0
    fi
    log "ERROR: git fetch failed: $out"
    exit 1
fi

new=$(git rev-parse --verify -q "refs/remotes/$REMOTE/$BRANCH") || {
    log "ERROR: cannot resolve $REMOTE/$BRANCH"
    exit 1
}
old=$(git rev-parse HEAD)
current_branch=$(git symbolic-ref -q --short HEAD || true)

if [ "$old" = "$new" ]; then
    if [ "$current_branch" != "$BRANCH" ]; then
        git checkout -q -f -B "$BRANCH" "$new" && log "switched to branch $BRANCH at ${new:0:7}"
    else
        log "up to date (${old:0:7})"
    fi
    exit 0
fi

log "updating ${old:0:7} -> ${new:0:7}"
if ! { git checkout -q -f -B "$BRANCH" "$new" && git reset -q --hard "$new"; }; then
    log "ERROR: could not check out $new"
    exit 1
fi

if git diff --name-only "$old" "$new" -- requirements.txt | grep -q .; then
    if [ -x "$VENV/bin/pip" ]; then
        log "requirements.txt changed; installing"
        if ! PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/pip" install --no-cache-dir -r requirements.txt; then
            log "ERROR: pip install failed; going back to ${old:0:7}"
            git checkout -q -f -B "$BRANCH" "$old"
            exit 1
        fi
    else
        log "WARNING: requirements.txt changed but $VENV has no pip; run bootstrap.sh"
    fi
fi

log "updated to ${new:0:7}: $(git log -1 --format=%s "$new")"
exit 10
