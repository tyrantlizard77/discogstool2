#!/bin/bash
# Regenerate the package locks: every wheel the app installs, at an exact
# version and SHA-256, resolved by the bundled Python itself.
#
#   packaging/lock_requirements.sh
#
# build_app.sh installs from them with --require-hashes, so a changed or
# substituted download fails the build.  Re-run after editing requirements.txt.

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
source "$HERE/pins.sh"
source "$HERE/fetch.sh"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fetch "$PBS_URL" "$PBS_FILE" "$PBS_SHA256"
tar -xzf "$CACHE/$PBS_FILE" -C "$WORK"
PY="$WORK/python/bin/python3"

# Wheels only, except rumps and packbits, which publish only sdists.  They are
# built with --no-build-isolation against the setuptools pinned in
# requirements-build.lock, so no unpinned build backend is ever fetched.
"$PY" -m pip install --quiet --dry-run --ignore-installed --only-binary=:all: \
    --no-binary=rumps,packbits --report "$WORK/app.json" -r "$ROOT/requirements.txt"
echo "setuptools" > "$WORK/build.txt"
"$PY" -m pip install --quiet --dry-run --ignore-installed --only-binary=:all: \
    --report "$WORK/build.json" -r "$WORK/build.txt"

"$PY" "$HERE/write_lock.py" "$WORK/app.json" "$HERE/requirements-app.lock" "from requirements.txt"
"$PY" "$HERE/write_lock.py" "$WORK/build.json" "$HERE/requirements-build.lock" "to build the sdists"
