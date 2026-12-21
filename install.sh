#!/bin/sh
# HomeMind installer / updater for Home Assistant.
#
# Run it in the Terminal & SSH add-on:
#   curl -fsSL https://raw.githubusercontent.com/sharsany/HomeMind/main/install.sh | sh
#
# Options (after `sh -s --`):
#   --restart     restart Home Assistant when done (uses the `ha` CLI)
#   --ref NAME    install a branch or tag instead of main, e.g. --ref v0.2.0
#
# Environment overrides:
#   HOMEMIND_REPO   repository URL (default: the GitHub repo below); a Gitea
#                   repository works too
#   GITHUB_TOKEN    GitHub access token, only needed if the GitHub repo is private
#   GITEA_TOKEN     Gitea access token, only needed if the repo is private
#   HA_CONFIG       Home Assistant config folder (default: auto-detect)

set -eu

REPO_URL="${HOMEMIND_REPO:-https://github.com/sharsany/HomeMind}"
REF="main"
RESTART=0

while [ $# -gt 0 ]; do
    case "$1" in
        --restart) RESTART=1 ;;
        --ref) shift; REF="${1:?--ref needs a branch or tag name}" ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '%s\n' "HomeMind: $*"; }
fail() { printf '%s\n' "HomeMind: ERROR: $*" >&2; exit 1; }

# Find the Home Assistant config folder.
if [ -n "${HA_CONFIG:-}" ]; then
    CONFIG_DIR="$HA_CONFIG"
elif [ -f /homeassistant/configuration.yaml ]; then
    CONFIG_DIR=/homeassistant
elif [ -f /config/configuration.yaml ]; then
    CONFIG_DIR=/config
else
    fail "can't find configuration.yaml. Set HA_CONFIG to your config folder."
fi

TARGET="$CONFIG_DIR/custom_components/homemind"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT INT TERM

REPO_URL="${REPO_URL%/}"
REPO_URL="${REPO_URL%.git}"
AUTH=""
case "$REPO_URL" in
    https://github.com/*)
        # The API works for private repos too; plain archive links don't.
        ARCHIVE_URL="https://api.github.com/repos/${REPO_URL#https://github.com/}/tarball/$REF"
        [ -z "${GITHUB_TOKEN:-}" ] || AUTH="Authorization: Bearer $GITHUB_TOKEN"
        ;;
    *)
        ARCHIVE_URL="$REPO_URL/archive/$REF.tar.gz"
        [ -z "${GITEA_TOKEN:-}" ] || AUTH="Authorization: token $GITEA_TOKEN"
        ;;
esac
say "downloading $ARCHIVE_URL"
if [ -n "$AUTH" ]; then
    curl -fsSL -H "$AUTH" "$ARCHIVE_URL" -o "$TMP/homemind.tar.gz" \
        || fail "download failed. Check the URL, branch/tag and token."
else
    curl -fsSL "$ARCHIVE_URL" -o "$TMP/homemind.tar.gz" \
        || fail "download failed. If the repo is private, set GITHUB_TOKEN or GITEA_TOKEN."
fi

tar -xzf "$TMP/homemind.tar.gz" -C "$TMP" || fail "the download is not a valid archive."

MANIFEST="$(find "$TMP" -path '*/custom_components/homemind/manifest.json' | head -n 1)"
[ -n "$MANIFEST" ] || fail "the archive doesn't contain custom_components/homemind."
SRC="$(dirname "$MANIFEST")"
NEW_VERSION="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$MANIFEST")"

OLD_VERSION=""
if [ -f "$TARGET/manifest.json" ]; then
    OLD_VERSION="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "$TARGET/manifest.json")"
fi

# Swap in the new copy, keeping the old one until the copy succeeds.
mkdir -p "$CONFIG_DIR/custom_components"
rm -rf "$TARGET.new" "$TARGET.old"
cp -R "$SRC" "$TARGET.new"
[ -d "$TARGET" ] && mv "$TARGET" "$TARGET.old"
mv "$TARGET.new" "$TARGET"
rm -rf "$TARGET.old"

if [ -n "$OLD_VERSION" ]; then
    say "updated $OLD_VERSION -> $NEW_VERSION ($REF) in $TARGET"
else
    say "installed $NEW_VERSION ($REF) in $TARGET"
fi

if [ "$RESTART" -eq 1 ]; then
    command -v ha >/dev/null 2>&1 || fail "the 'ha' command isn't available; restart from Settings > System."
    say "restarting Home Assistant..."
    ha core restart
else
    say "restart Home Assistant to load it: Settings > System > Restart (or run: ha core restart)"
fi
