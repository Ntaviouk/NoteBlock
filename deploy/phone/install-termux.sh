#!/bin/bash
# Installs the Termux-side files from this checkout: the `noteblock` CLI, the two runit services
# and the Termux:Boot script. Idempotent; run natively in Termux (bootstrap.sh and the updater
# call it). Files are replaced atomically (write + rename), so running services are unaffected.
# Existing `down` files (a service switched off) are never touched.
set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
HOME="${HOME:-/data/data/com.termux/files/home}"
SVDIR="${SVDIR:-$PREFIX/var/service}"
QUIET=0
[ "${1:-}" = "--quiet" ] && QUIET=1

say() { [ "$QUIET" = 1 ] || echo "$*"; }

put() { # put SRC DST MODE
    mkdir -p "$(dirname "$2")"
    cp "$1" "$2.new.$$"
    chmod "$3" "$2.new.$$"
    mv -f "$2.new.$$" "$2"
}

has_token() {
    grep -Eq "^DISCORD_TOKEN=[\"']?[^\"'[:space:]]" "$SRC/../../.env" 2>/dev/null
}

put "$SRC/noteblock" "$PREFIX/bin/noteblock" 755
say "installed $PREFIX/bin/noteblock"

put "$SRC/termux/boot" "$HOME/.termux/boot/00-noteblock" 755
say "installed $HOME/.termux/boot/00-noteblock"

install_service() { # install_service NAME RUN [FINISH [CONTROL]]
    local name="$1" dir="$SVDIR/$1" new=0
    [ -d "$dir" ] || new=1
    mkdir -p "$dir/log"
    put "$SRC/termux/$2" "$dir/run" 755
    if [ -n "${3:-}" ]; then put "$SRC/termux/$3" "$dir/finish" 755; fi
    if [ -n "${4:-}" ]; then # runit control/t and control/d: stop the bot's python directly (proot drops TERM)
        put "$SRC/termux/$4" "$dir/control/t" 755
        put "$SRC/termux/$4" "$dir/control/d" 755
    fi
    put "$SRC/termux/log.run" "$dir/log/run" 755
    # A new bot service stays down until DISCORD_TOKEN is filled in (`noteblock start`).
    if [ "$new" = 1 ] && [ "$name" = noteblock ] && ! has_token; then
        touch "$dir/down"
    fi
    say "installed service $name"
}

install_service noteblock noteblock.run noteblock.finish noteblock.control-t
install_service noteblock-updater updater.run
