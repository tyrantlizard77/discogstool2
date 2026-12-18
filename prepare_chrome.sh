#!/usr/bin/env bash
# prepare_chrome.sh — Everything the Chrome Web Store needs that a script can make.
#
# The Web Store API can't create an item or fill in its listing, so the first
# upload is made by hand in the dashboard. This makes all of it beforehand,
# in dist/chrome-store/: the zip, the store icon, screenshots, promo tiles,
# and listing.md with every field's text and the privacy answers.
#
# Usage:
#   ./prepare_chrome.sh                       # build, zip, images, listing.md
#   ./prepare_chrome.sh --credentials         # what to set up in Google Cloud
#   ./prepare_chrome.sh --credentials FILE    # sign in with that OAuth client's
#                                             # JSON; saves ~/.discogstool/cws_auth
#                                             # for publish_chrome.sh
# See docs/chrome-webstore-setup.md.

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
[[ -x "$PY" ]] || PY="python3"

case "${1:-}" in
    --credentials) shift; exec "$PY" "$ROOT/ext/chrome_store.py" credentials "$@" ;;
    "") ;;
    *) sed -n '9,14p' "$0" >&2; exit 2 ;;
esac

"$ROOT/build_ext.sh" chrome
EXT="$ROOT/chrome-ext"
OUT="$ROOT/dist/chrome-store"
VERSION="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['version'])" "$EXT/manifest.json")"

rm -rf "$OUT"
mkdir -p "$OUT"
ZIP="$OUT/discogs-label-printer-chrome-${VERSION}.zip"
# The manifest must sit at the archive root, so zip the directory's contents.
( cd "$EXT" && zip -qr "$ZIP" . -x '.*' )
echo "  $(basename "$ZIP")"
"$PY" "$ROOT/ext/chrome_store.py" assets "$OUT" "$EXT"

cat <<MSG

Ready in dist/chrome-store/. Now, in the dashboard (https://chrome.google.com/webstore/devconsole/):

  1. First time only: register (one-off fee), turn on 2-Step Verification
     for the Google account, and on the Settings page enter a contact email
     and verify it (the dashboard won't publish anything until it is).
  2. Add new item > upload $(basename "$ZIP").
  3. Fill in Store listing, Privacy and Distribution from listing.md, with the
     images from this folder. Visibility: Unlisted. Submit for review.
  4. ./prepare_chrome.sh --credentials, for publish_chrome.sh's later releases.
MSG
if [[ "$(uname)" == Darwin && -t 1 ]]; then
    open "$OUT"
fi
