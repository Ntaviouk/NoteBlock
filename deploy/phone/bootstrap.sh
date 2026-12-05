#!/bin/bash
# NoteBlock phone bootstrap. Run in Termux (F-Droid build):
#
#   curl -fsSL https://raw.githubusercontent.com/Ntaviouk/NoteBlock/main/deploy/phone/bootstrap.sh | bash
#
# Idempotent: safe to run again (updates packages, refreshes the Termux-side files and the Python
# requirements; never overwrites .env or the cookie file).
#   GITHUB_USER  GitHub account whose ssh keys may log in (default: Ntaviouk)
#   GITHUB_REPO  owner/name of the repository to deploy (default: Ntaviouk/NoteBlock)
#   UPDATE_DENO  set to 1 to download the latest deno again
#
# Everything is wrapped in main() and called on the last line, so bash has read the whole script
# before anything runs and commands can't swallow the rest of a piped script from stdin.
set -eu

GITHUB_USER="${GITHUB_USER:-Ntaviouk}"
GITHUB_REPO="${GITHUB_REPO:-Ntaviouk/NoteBlock}"
DISTRO=debian

step() { printf '\n==> %s\n' "$*"; }
die() {
    echo "ERROR: $*" >&2
    exit 1
}

rootfs() {
    local base="$PREFIX/var/lib/proot-distro" r
    for r in "$base/containers/$DISTRO/rootfs" "$base/installed-rootfs/$DISTRO"; do
        if [ -e "$r/usr/bin/apt-get" ]; then
            echo "$r"
            return
        fi
    done
    return 1
}

phone_ip() {
    local ip=""
    if command -v ip >/dev/null 2>&1; then
        ip=$(ip -4 -o addr show wlan0 2>/dev/null | sed -n 's/.* inet \([0-9.]*\).*/\1/p' | head -n 1)
        [ -n "$ip" ] || ip=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)
    fi
    if [ -z "$ip" ] && command -v ifconfig >/dev/null 2>&1; then
        ip=$(ifconfig wlan0 2>/dev/null | sed -n 's/.*inet \(addr:\)\{0,1\}\([0-9.]*\).*/\2/p' | head -n 1)
    fi
    echo "${ip:-<phone-ip>}"
}

# The part that runs inside Debian. Written to a file in the rootfs so no quoting is needed.
write_debian_script() {
    {
        printf 'export REPO_URL=%q UPDATE_DENO=%q\n' "https://github.com/$GITHUB_REPO.git" "${UPDATE_DENO:-0}"
        cat <<'DEBIAN_EOF'
set -eu
export DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1
APP=/root/NoteBlock

say() { printf '  [debian] %s\n' "$*"; }

# apt's sandbox user needs setgroups(), which proot does not support
echo 'APT::Sandbox::User "root";' >/etc/apt/apt.conf.d/99noteblock-proot

say "apt packages"
apt-get update
apt-get install -y --no-install-recommends python3 python3-venv ffmpeg libopus0 git curl unzip ca-certificates
python3 --version

# deno: the JS runtime yt-dlp needs for YouTube (found on PATH, nothing to configure)
if [ "${UPDATE_DENO:-0}" = 1 ] || ! command -v deno >/dev/null 2>&1; then
    case "$(uname -m)" in
        aarch64 | arm64) target=aarch64-unknown-linux-gnu ;;
        x86_64) target=x86_64-unknown-linux-gnu ;;
        *) target="" ;;
    esac
    if [ -n "$target" ]; then
        say "downloading deno ($target)"
        curl -fsSL -o /tmp/deno.zip "https://github.com/denoland/deno/releases/latest/download/deno-$target.zip"
        unzip -o -q /tmp/deno.zip -d /usr/local/bin deno
        chmod 755 /usr/local/bin/deno
        rm -f /tmp/deno.zip
    else
        say "WARNING: no deno build for $(uname -m); YouTube may not work"
    fi
fi
deno --version | head -n 1 || say "WARNING: deno does not run here; YouTube may not work"

if [ -d "$APP/.git" ]; then
    say "repository exists; fetching"
    git -C "$APP" fetch --quiet origin || say "WARNING: git fetch failed"
else
    say "cloning $REPO_URL (production, else main)"
    git clone --quiet --branch production "$REPO_URL" "$APP" 2>/dev/null \
        || git clone --quiet --branch main "$REPO_URL" "$APP"
fi
git -C "$APP" log -1 --format='  [debian] at %h on branch %D: %s'

cd "$APP"
[ -x .venv/bin/python ] || python3 -m venv .venv
say "pip install -r requirements.txt"
.venv/bin/pip install --no-cache-dir -r requirements.txt
.venv/bin/python -c "import davey, discord, yt_dlp, nacl; import noteblock.bot" \
    && say "Python imports OK"
ffmpeg -version | head -n 1

if [ ! -f .env ]; then
    cp .env.example .env
    say "created $APP/.env from .env.example"
fi
mkdir -p .run
DEBIAN_EOF
    } >"$ROOTFS_DIR/root/.noteblock-debian-setup.sh"
}

main() {
    [ -n "${PREFIX:-}" ] && [ -d "$PREFIX/bin" ] || die "run this inside Termux"
    case "$(uname -m)" in aarch64 | arm64) ;; *) echo "WARNING: $(uname -m) is not arm64; this was written for an arm64 phone" ;; esac
    export HOME="${HOME:-/data/data/com.termux/files/home}"
    export SVDIR="$PREFIX/var/service" LOGDIR="$PREFIX/var/log"

    step "Termux packages"
    export DEBIAN_FRONTEND=noninteractive
    pkg update -y -o Dpkg::Options::=--force-confnew
    pkg upgrade -y -o Dpkg::Options::=--force-confnew
    pkg install -y -o Dpkg::Options::=--force-confnew proot-distro git openssh termux-services curl nano
    command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true

    step "Debian (proot-distro)"
    if rootfs >/dev/null; then
        echo "already installed"
    else
        proot-distro install "$DISTRO"
    fi
    ROOTFS_DIR="$(rootfs)" || die "the Debian rootfs was not found under $PREFIX/var/lib/proot-distro"

    step "Setting up Debian: packages, deno, repository, venv"
    write_debian_script
    proot-distro login "$DISTRO" --shared-tmp -- bash /root/.noteblock-debian-setup.sh
    rm -f "$ROOTFS_DIR/root/.noteblock-debian-setup.sh"
    local app="$ROOTFS_DIR/root/NoteBlock"

    step "Termux services, boot script and the noteblock command"
    bash "$app/deploy/phone/install-termux.sh"

    step "SSH"
    GITHUB_USER="$GITHUB_USER" bash "$app/deploy/phone/ssh-setup.sh" || echo "WARNING: ssh setup failed"

    step "Starting the service supervisor"
    service-daemon start >/dev/null 2>&1 || true
    sleep 6 # runsvdir rescans its directory every few seconds

    local has_token=no
    grep -Eq "^DISCORD_TOKEN=[\"']?[^\"'[:space:]]" "$app/.env" && has_token=yes

    local ip user
    ip="$(phone_ip)"
    user="$(whoami)"
    printf '\n==================== NoteBlock phone setup done ====================\n\n'
    echo "Bot config (.env), in Termux:"
    echo "  $app/.env"
    echo "  edit it with: noteblock edit-env"
    echo "Cookie file (optional, YouTube): save cookies.txt as"
    echo "  $app/cookies.txt"
    echo "  and add this line to .env: YTDLP_COOKIES_FILE=/root/NoteBlock/cookies.txt"
    echo
    echo "From your PC:"
    echo "  ssh -p 8022 -i ~/.ssh/noteblock-phone $user@$ip"
    echo
    if [ "$has_token" = yes ]; then
        echo "DISCORD_TOKEN is set; the bot is starting. Check: noteblock status"
    else
        echo "The bot is NOT started: DISCORD_TOKEN is empty."
        echo "  1. noteblock edit-env      (fill in DISCORD_TOKEN, save with Ctrl+O, exit with Ctrl+X)"
        echo "  2. noteblock start"
    fi
    echo
    echo "Also: open the Termux:Boot app once so Android lets it start at boot."
    echo "Commands: noteblock status | logs | start | stop | restart | update | edit-env"
}


main "$@" </dev/null
