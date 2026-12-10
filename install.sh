#!/usr/bin/env sh
# Install Uroboros on Linux and Termux.
#
#   sh install.sh --release-manifest release.json  # install an attested release
#   sh install.sh --service   # + systemd user service (VPS)
#   sh install.sh --boot      # + autostart via Termux:Boot
#   sh install.sh --no-start  # install only, don't start
#
# Install directory: $UROBOROS_DIR (default ~/uroboros).
set -eu

REPO="https://github.com/asykixd/uroboros"
DIR="${UROBOROS_DIR:-$HOME/uroboros}"
SERVICE=0
BOOT=0
START=1
RELEASE_MANIFEST=

while [ "$#" -gt 0 ]; do
    case "$1" in
        --service) SERVICE=1 ;;
        --boot) BOOT=1 ;;
        --no-start) START=0 ;;
        --release-manifest)
            [ "$#" -ge 2 ] || { echo "Missing release manifest path" >&2; exit 2; }
            RELEASE_MANIFEST="$2"
            shift ;;
        -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

IS_TERMUX=0
case "${PREFIX:-}" in *com.termux*) IS_TERMUX=1 ;; esac

# --- system dependencies ---

if [ "$IS_TERMUX" = 1 ]; then
    say "Termux: installing Python and build dependencies for pydantic-core and cryptography"
    pkg update -y
    pkg install -y python git rust clang pkg-config libffi openssl
else
    command -v git >/dev/null 2>&1 || fail "git required: sudo apt install git (or your package manager)"
    command -v python3 >/dev/null 2>&1 || fail "Python 3.10+ required: sudo apt install python3 python3-venv"
fi

PYTHON="$(command -v python3 || command -v python)"
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
    || fail "Python 3.10+ required, found $("$PYTHON" -V 2>&1)"
if [ "$IS_TERMUX" = 0 ]; then
    "$PYTHON" -c 'import venv, ensurepip' 2>/dev/null \
        || fail "venv module missing: sudo apt install python3-venv"
fi

# --- source ---

if [ -n "$RELEASE_MANIFEST" ]; then
    command -v gh >/dev/null 2>&1 || fail "GitHub CLI (gh) is required to verify the release"
    release=$("$PYTHON" - "$RELEASE_MANIFEST" "$0" <<'PY'
import hashlib
import json
import re
import sys
from pathlib import Path

with Path(sys.argv[1]).open("rb") as file:
    payload = file.read(65537)
if len(payload) > 65536:
    raise SystemExit("Release manifest is too large")
metadata = json.loads(payload)
tag, commit = metadata.get("tag", ""), metadata.get("commit", "")
if (
    metadata.get("schema") != 1 or metadata.get("repository") != "asykixd/uroboros"
    or not re.fullmatch(r"v[0-9][0-9A-Za-z.+-]*", tag) or not re.fullmatch(r"[0-9a-f]{40}", commit)
    or hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest() != metadata.get("sha256", {}).get("install.sh")
):
    raise SystemExit("Invalid release manifest or installer digest")
print(tag, commit)
PY
    ) || fail "Could not validate the release manifest"
    tag=${release%% *}
    commit=${release#* }
    gh attestation verify "$RELEASE_MANIFEST" --repo asykixd/uroboros \
        --signer-workflow asykixd/uroboros/.github/workflows/publish.yml \
        --source-ref "refs/tags/$tag" --source-digest "$commit" --deny-self-hosted-runners
    if [ -d "$DIR/.git" ]; then
        [ -z "$(git -C "$DIR" status --porcelain)" ] || fail "Release installation requires a clean checkout"
        git -C "$DIR" fetch --no-tags "$REPO" "refs/tags/$tag"
        [ "$(git -C "$DIR" rev-parse 'FETCH_HEAD^{commit}')" = "$commit" ] || fail "Release tag changed"
        git -C "$DIR" merge --ff-only "$commit"
    else
        git clone --no-checkout "$REPO" "$DIR"
        [ "$(git -C "$DIR" rev-parse "refs/tags/$tag^{commit}")" = "$commit" ] || fail "Release tag changed"
        git -C "$DIR" switch --force-create master "$commit"
    fi
    [ "$(git -C "$DIR" rev-parse HEAD)" = "$commit" ] || fail "Checkout does not match the release"
elif [ -d "$DIR/.git" ]; then
    say "Updating $DIR"
    git -C "$DIR" pull --ff-only
else
    say "Cloning into $DIR"
    git clone "$REPO" "$DIR"
fi
cd "$DIR"

# --- virtualenv ---

if [ ! -x .venv/bin/python ]; then
    say "Creating virtualenv"
    "$PYTHON" -m venv .venv
fi
say "Installing dependencies (building them in Termux may take a few minutes)"
if [ -n "$RELEASE_MANIFEST" ]; then
    .venv/bin/python -m pip --isolated install --disable-pip-version-check -q \
        --upgrade -c .github/constraints.txt pip setuptools
    .venv/bin/python -m pip --isolated install --disable-pip-version-check -q \
        --no-build-isolation -c .github/constraints.txt -e .
else
    .venv/bin/python -m pip install --disable-pip-version-check -q --upgrade pip
    .venv/bin/python -m pip install --disable-pip-version-check -q -e .
fi

# --- autostart ---

if [ "$SERVICE" = 1 ]; then
    command -v systemctl >/dev/null 2>&1 || fail "systemd not found: --service needs Linux with systemd"
    UNIT_DIR="$HOME/.config/systemd/user"
    mkdir -p "$UNIT_DIR"
    sed "s|%h/uroboros|$DIR|g" deploy/uroboros.service > "$UNIT_DIR/uroboros.service"
    systemctl --user daemon-reload
    say "Service installed: $UNIT_DIR/uroboros.service"
    echo "  To keep it running while logged out: sudo loginctl enable-linger $USER"
fi

if [ "$BOOT" = 1 ]; then
    [ "$IS_TERMUX" = 1 ] || fail "--boot is Termux-only"
    mkdir -p "$HOME/.termux/boot"
    sed "s|\$HOME/uroboros|$DIR|g" deploy/termux-boot.sh > "$HOME/.termux/boot/uroboros"
    chmod +x "$HOME/.termux/boot/uroboros"
    say "Autostart installed: ~/.termux/boot/uroboros (needs the Termux:Boot app)"
fi

# --- first run ---

say "Done."
if [ "$SERVICE" = 1 ]; then
    echo "Log in once from the console (the service runs the bot after that):"
    echo "  cd $DIR && .venv/bin/python -m uroboros"
    echo "After login stop it (Ctrl+C) and start the service:"
    echo "  systemctl --user enable --now uroboros"
elif [ "$START" = 1 ]; then
    say "Starting Uroboros: the program will show where to read the login link"
    exec .venv/bin/python -m uroboros
else
    echo "Run: cd $DIR && .venv/bin/python -m uroboros"
fi
