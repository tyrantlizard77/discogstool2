# Pinned inputs for build_app.sh: what to download, and the SHA-256 it must have.
# Each checksum was checked against a second, independent source when pinned
# (2026-12-17): python-build-standalone's SHA256SUMS for the release, and
# Homebrew's formula for the other three.  Change a version, change its hash.

PBS_VERSION="3.13.18+20261210"
PBS_FILE="cpython-${PBS_VERSION}-aarch64-apple-darwin-install_only_stripped.tar.gz"
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261210/cpython-3.13.18%2B20261210-aarch64-apple-darwin-install_only_stripped.tar.gz"
PBS_SHA256="8c4a13c2e1f8cd5baad0c25c9a0d8a68b916805d0aa1078a62861d32ec0058f1"
# The same build's "full" archive: only its licenses/ is used, because the
# install_only archive leaves out the licences of what it links statically
# (OpenSSL, sqlite, libedit, mpdecimal…).
PBS_FULL_FILE="cpython-${PBS_VERSION}-aarch64-apple-darwin-pgo+lto-full.tar.zst"
PBS_FULL_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261210/cpython-3.13.18%2B20261210-aarch64-apple-darwin-pgo%2Blto-full.tar.zst"
PBS_FULL_SHA256="024dfdb19b3be1cf897a5b3bd9f2b38bc757f57b8f3be298f65c2eae8e5a3ea8"

FFMPEG_VERSION="9.1"
FFMPEG_FILE="ffmpeg-${FFMPEG_VERSION}.tar.xz"
FFMPEG_URL="https://ffmpeg.org/releases/${FFMPEG_FILE}"
FFMPEG_SHA256="1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433"

NORMALIZE_VERSION="0.7.7"
NORMALIZE_FILE="normalize-${NORMALIZE_VERSION}.tar.gz"
NORMALIZE_URL="https://download.savannah.nongnu.org/releases/normalize/${NORMALIZE_FILE}"
NORMALIZE_SHA256="6055a2abccc64296e1c38f9652f2056d3a3c096538e164b8b9526e10b486b3d8"

FRIBIDI_VERSION="1.0.18"
FRIBIDI_FILE="fribidi-${FRIBIDI_VERSION}.tar.xz"
FRIBIDI_URL="https://github.com/fribidi/fribidi/releases/download/v${FRIBIDI_VERSION}/${FRIBIDI_FILE}"
FRIBIDI_SHA256="1de5e8073d035388b71d0b2d452b1da1f8caeea8a7702997b401fe1b6250727f"

MACOS_MIN="15.0"
