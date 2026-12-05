#!/bin/bash
# Termux-side: key-only sshd on port 8022, authorized_keys fetched from GitHub.
# Safe to re-run (keys are appended once; sshd_config settings are replaced, not duplicated).
#   GITHUB_USER   whose https://github.com/<user>.keys to trust (default: Ntaviouk)
set -eu

PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
HOME="${HOME:-/data/data/com.termux/files/home}"
GITHUB_USER="${GITHUB_USER:-Ntaviouk}"
SSH_DIR="$HOME/.ssh"
AUTH="$SSH_DIR/authorized_keys"
CONF="$PREFIX/etc/ssh/sshd_config"

mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"
touch "$AUTH"
chmod 600 "$AUTH"

if keys=$(curl -fsSL --max-time 20 "https://github.com/$GITHUB_USER.keys"); then
    added=0
    while IFS= read -r key; do
        case "$key" in
            ssh-* | ecdsa-* | sk-*)
                if ! grep -qxF "$key" "$AUTH"; then
                    echo "$key" >>"$AUTH"
                    added=$((added + 1))
                fi
                ;;
        esac
    done <<<"$keys"
    echo "authorized_keys: $added new key(s) from github.com/$GITHUB_USER"
else
    echo "WARNING: could not fetch https://github.com/$GITHUB_USER.keys" >&2
fi
if ! grep -q . "$AUTH"; then
    echo "WARNING: $AUTH is empty, so nobody can log in over ssh. Add a public key to the GitHub account and run: noteblock ssh-keys" >&2
fi

# Replace the settings we manage (also commented-out defaults), then append ours.
mkdir -p "$(dirname "$CONF")"
touch "$CONF"
tmp="$CONF.new.$$"
grep -Ev '^[#[:space:]]*(Port|PasswordAuthentication|KbdInteractiveAuthentication|PubkeyAuthentication|PermitEmptyPasswords)[[:space:]]|^# NoteBlock: ' "$CONF" >"$tmp" || true
cat >>"$tmp" <<'CONF_EOF'
# NoteBlock: key-only login
Port 8022
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
CONF_EOF
mv -f "$tmp" "$CONF"

if command -v sshd >/dev/null 2>&1; then
    sshd -t || {
        echo "WARNING: sshd_config check failed" >&2
        exit 1
    }
    pidfile="$PREFIX/var/run/sshd.pid"
    if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
        kill -HUP "$(cat "$pidfile")" # reload without dropping open sessions
        echo "sshd reloaded"
    else
        sshd
        echo "sshd started"
    fi
fi
