#!/bin/bash
# Build DiscogsTool.app and its DMG, for Apple Silicon on macOS 15+.
#
#   packaging/build_app.sh            app + self-test + DMG in dist/
#   packaging/build_app.sh --no-dmg   app + self-test only
#
# Needs only the Xcode Command Line Tools: no Homebrew, no system Python.
# Everything downloaded is pinned and SHA-256 checked (pins.sh, and the
# --require-hashes locks from lock_requirements.sh).  The app is ad-hoc
# signed; recipients approve it once in Privacy & Security.
#
# Layout of the bundle:
#   Contents/MacOS/DiscogsTool       launcher.c (menu app, tools, self-test)
#   Contents/Resources/python/       relocatable CPython + the locked packages
#   Contents/Resources/app/          the project's scripts and models
#   Contents/Resources/bin/          ffmpeg (LGPL, minimal) and normalize
#   Contents/Frameworks/             libfribidi, for Pillow's Raqm

set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
set -a                      # the pins are exported, for the NOTICES template
source "$HERE/pins.sh"
set +a
source "$HERE/fetch.sh"

MAKE_DMG=1
for arg in "$@"; do
    case "$arg" in
        --no-dmg) MAKE_DMG=0 ;;
        *) echo "usage: $0 [--no-dmg]" >&2; exit 2 ;;
    esac
done

[[ "$(uname -m)" == arm64 ]] || { echo "error: build on Apple Silicon" >&2; exit 1; }
xcode-select -p >/dev/null 2>&1 || { echo "error: run xcode-select --install" >&2; exit 1; }

# Nothing from the builder's shell may reach the compilers or pip.
unset CFLAGS CXXFLAGS CPPFLAGS LDFLAGS LIBRARY_PATH CPATH PKG_CONFIG_PATH \
      PYTHONPATH PYTHONHOME PYTHONSTARTUP PIP_INDEX_URL PIP_EXTRA_INDEX_URL
export MACOSX_DEPLOYMENT_TARGET="$MACOS_MIN"
export PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INPUT=1
ARCHFLAGS="-arch arm64 -mmacosx-version-min=$MACOS_MIN"
JOBS="$(sysctl -n hw.ncpu)"

VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"$/\1/p' "$ROOT/app_core.py")"
[[ -n "$VERSION" ]] || { echo "error: no APP_VERSION in app_core.py" >&2; exit 1; }
if [[ -n "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]]; then
    echo "warning: uncommitted changes; the bundle won't match any commit" >&2
fi

BUILD="$ROOT/build"
NATIVE="$BUILD/native"
APPDIR="$BUILD/DiscogsTool.app"
mkdir -p "$NATIVE"

echo "==> Sources"
fetch "$PBS_URL" "$PBS_FILE" "$PBS_SHA256"
fetch "$PBS_FULL_URL" "$PBS_FULL_FILE" "$PBS_FULL_SHA256"
fetch "$FFMPEG_URL" "$FFMPEG_FILE" "$FFMPEG_SHA256"
fetch "$NORMALIZE_URL" "$NORMALIZE_FILE" "$NORMALIZE_SHA256"
fetch "$FRIBIDI_URL" "$FRIBIDI_FILE" "$FRIBIDI_SHA256"

# ── Native tools, rebuilt only when their recipe changes ─────────────────────

# Exactly what dt_process and the self-test use.  configure silently ignores
# a name it doesn't know (the raw PCM muxers are pcm_s24le, not s24le), so
# every name is checked against its own lists first.
FF_PROTOCOLS="file,pipe"
FF_DEMUXERS="wav,aiff,flac,mov,mp3"
FF_PARSERS="flac,mpegaudio"
FF_DECODERS="pcm_u8,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_f64le,pcm_s16be,pcm_s24be,flac,alac,mp3float"
FF_ENCODERS="pcm_s16be,pcm_s16le,pcm_s24le,pcm_s32le,alac,flac"
FF_MUXERS="aiff,ipod,pcm_s16le,pcm_s24le,pcm_s32le,flac"
FF_FILTERS="aresample,aformat,anull"
FF_ARGS=(--cc=clang --arch=arm64 --enable-static --disable-shared
    --disable-autodetect --disable-everything --disable-doc --disable-debug
    --disable-ffplay --disable-ffprobe --disable-network --disable-avdevice
    --disable-swscale
    --enable-protocol="$FF_PROTOCOLS" --enable-demuxer="$FF_DEMUXERS"
    --enable-parser="$FF_PARSERS" --enable-decoder="$FF_DECODERS"
    --enable-encoder="$FF_ENCODERS" --enable-muxer="$FF_MUXERS"
    --enable-filter="$FF_FILTERS"
    --extra-cflags="-mmacosx-version-min=$MACOS_MIN"
    --extra-ldflags="-mmacosx-version-min=$MACOS_MIN")

# built NAME RECIPE: true if NAME was already built from RECIPE
built() { [[ -f "$NATIVE/$1.stamp" && "$(cat "$NATIVE/$1.stamp")" == "$2" ]]; }
unpack() { rm -rf "$NATIVE/src/$2"; mkdir -p "$NATIVE/src"; tar -xf "$CACHE/$1" -C "$NATIVE/src"; }

recipe="$FFMPEG_SHA256 ${FF_ARGS[*]}"
if ! built ffmpeg "$recipe"; then
    echo "==> ffmpeg $FFMPEG_VERSION"
    unpack "$FFMPEG_FILE" "ffmpeg-$FFMPEG_VERSION"
    cd "$NATIVE/src/ffmpeg-$FFMPEG_VERSION"
    for kind in protocol demuxer parser decoder encoder muxer filter; do
        var="FF_$(echo "${kind}s" | tr a-z A-Z)"
        known=" $(./configure --list-${kind}s | tr -s ' \t\n' ' ') "
        for name in ${!var//,/ }; do
            [[ "$known" == *" $name "* ]] || { echo "error: ffmpeg has no $kind '$name'" >&2; exit 1; }
        done
    done
    ./configure "${FF_ARGS[@]}" > "$NATIVE/ffmpeg-configure.log"
    grep -q "^License: LGPL" "$NATIVE/ffmpeg-configure.log" || { echo "error: ffmpeg isn't LGPL" >&2; exit 1; }
    make -j"$JOBS" ffmpeg > "$NATIVE/ffmpeg-make.log" 2>&1
    cp ffmpeg "$NATIVE/ffmpeg"
    echo "$recipe" > "$NATIVE/ffmpeg.stamp"
fi

recipe="$NORMALIZE_SHA256 --without-mad --without-audiofile $ARCHFLAGS"
if ! built normalize "$recipe"; then
    echo "==> normalize $NORMALIZE_VERSION"
    unpack "$NORMALIZE_FILE" "normalize-$NORMALIZE_VERSION"
    cd "$NATIVE/src/normalize-$NORMALIZE_VERSION"
    # dt_process only ever gives it WAV, which it reads itself; libmad (MP3)
    # and audiofile would only add libraries to carry.
    CFLAGS="-O2 $ARCHFLAGS" ./configure --without-mad --without-audiofile \
        --disable-nls --disable-xmms --disable-helper-search \
        --disable-dependency-tracking > "$NATIVE/normalize-configure.log"
    make -j"$JOBS" > "$NATIVE/normalize-make.log" 2>&1
    cp src/normalize "$NATIVE/normalize"
    echo "$recipe" > "$NATIVE/normalize.stamp"
fi

recipe="$FRIBIDI_SHA256 $ARCHFLAGS"
if ! built fribidi "$recipe"; then
    echo "==> fribidi $FRIBIDI_VERSION"
    unpack "$FRIBIDI_FILE" "fribidi-$FRIBIDI_VERSION"
    cd "$NATIVE/src/fribidi-$FRIBIDI_VERSION"
    # pkg-config is only used to install fribidi.pc; only the library is
    # built, since the man pages need c2man.
    CFLAGS="-O2 $ARCHFLAGS" ./configure PKG_CONFIG=/usr/bin/true --disable-static \
        --enable-shared --disable-dependency-tracking > "$NATIVE/fribidi-configure.log"
    make -C gen.tab > "$NATIVE/fribidi-make.log" 2>&1
    make -j"$JOBS" -C lib >> "$NATIVE/fribidi-make.log" 2>&1
    cp lib/.libs/libfribidi.0.dylib "$NATIVE/libfribidi.0.dylib"
    install_name_tool -id @rpath/libfribidi.0.dylib "$NATIVE/libfribidi.0.dylib"
    echo "$recipe" > "$NATIVE/fribidi.stamp"
fi
cd "$ROOT"

# ── The bundle ────────────────────────────────────────────────────────────────

echo "==> DiscogsTool.app $VERSION"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/Contents/"{MacOS,Resources/bin,Resources/app,Frameworks}
RES="$APPDIR/Contents/Resources"
tar -xzf "$CACHE/$PBS_FILE" -C "$RES"
PY="$RES/python/bin/python3"
SITE="$("$PY" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"

echo "==> Python packages"
# rumps and packbits ship only sdists: they are built here against the
# pinned setuptools, without build isolation, so no unpinned backend is
# fetched.  Everything else is a wheel.
"$PY" -m pip install --quiet --no-deps --require-hashes --only-binary=:all: \
    -r "$HERE/requirements-build.lock"
"$PY" -m pip install --quiet --no-deps --require-hashes --only-binary=:all: \
    --no-binary=rumps,packbits --no-build-isolation -r "$HERE/requirements-app.lock"
"$PY" -m pip check
"$PY" -m pip uninstall --quiet -y setuptools

echo "==> Launcher"
INC="$("$PY" -c 'import sysconfig; print(sysconfig.get_path("include"))')"
clang -O2 $ARCHFLAGS -Wall -Werror -I"$INC" -L"$RES/python/lib" -lpython3.13 \
    -Wl,-rpath,@executable_path/../Resources/python/lib \
    -o "$APPDIR/Contents/MacOS/DiscogsTool" "$HERE/launcher.c"

echo "==> Project files"
# The scripts and modules the app runs, nothing for development.
# (glob) makes * stop at /, so *.py is the top-level modules only.
( cd "$ROOT" && git ls-files -z -- ':(glob)*.py' dt_app dt_server dt_label \
    dt_process dt_collection dt_bpm settings.html icons/menubar.tiff LICENSE models/LICENSE \
    models/README.md ':(glob)models/*.onnx' packaging/selftest.py \
  | xargs -0 -I{} rsync -R {} "$RES/app/" )
[[ -f "$RES/app/packaging/selftest.py" && -f "$RES/app/dt_app" ]] || { echo "error: project files missing" >&2; exit 1; }

cp "$NATIVE/ffmpeg" "$NATIVE/normalize" "$RES/bin/"
cp "$HERE/AppIcon.icns" "$RES/"
cp "$NATIVE/libfribidi.0.dylib" "$APPDIR/Contents/Frameworks/"
# Pillow's Raqm dlopens it by this name.
ln -s libfribidi.0.dylib "$APPDIR/Contents/Frameworks/libfribidi.dylib"

"$PY" - "$APPDIR/Contents/Info.plist" "$VERSION" "$MACOS_MIN" <<'EOF'
import plistlib, sys
path, version, macos = sys.argv[1:]
plistlib.dump({
    "CFBundleIdentifier": "com.discogstool.app",
    "CFBundleName": "DiscogsTool",
    "CFBundleDisplayName": "DiscogsTool",
    "CFBundleExecutable": "DiscogsTool",
    "CFBundleIconFile": "AppIcon",
    "CFBundlePackageType": "APPL",
    "CFBundleShortVersionString": version,
    "CFBundleVersion": version,
    "CFBundleInfoDictionaryVersion": "6.0",
    "LSMinimumSystemVersion": macos,
    "LSArchitecturePriority": ["arm64"],
    "LSUIElement": True,                      # menu bar only, no Dock icon
    "LSApplicationCategoryType": "public.app-category.music",
    "NSHighResolutionCapable": True,
}, open(path, "wb"))
EOF

echo "==> Licences"
# Licence texts for everything bundled, and where its source is.  The Python
# packages keep theirs in their .dist-info folders, which stay in the bundle.
LIC="$RES/licenses"
mkdir -p "$LIC/python" "$LIC/ffmpeg" "$LIC/normalize" "$LIC/fribidi"
tar -xf "$CACHE/$PBS_FULL_FILE" -C "$LIC/python" --strip-components 2 'python/licenses/*'
tar -xf "$CACHE/$FFMPEG_FILE" -C "$LIC/ffmpeg" --strip-components 1 \
    "ffmpeg-$FFMPEG_VERSION/COPYING.LGPLv2.1" "ffmpeg-$FFMPEG_VERSION/LICENSE.md"
tar -xf "$CACHE/$NORMALIZE_FILE" -C "$LIC/normalize" --strip-components 1 "normalize-$NORMALIZE_VERSION/COPYING"
tar -xf "$CACHE/$FRIBIDI_FILE" -C "$LIC/fribidi" --strip-components 1 "fribidi-$FRIBIDI_VERSION/COPYING"
cp "$ROOT/LICENSE" "$LIC/DiscogsTool-LICENSE.txt"
"$PY" - "$HERE/NOTICES.txt" "$LIC/NOTICES.txt" "$VERSION" <<'PYEOF'
import os, re, sys
src, out, version = sys.argv[1:]
values = dict(os.environ, VERSION=version)
text = open(src).read()
missing = sorted(set(re.findall(r"@(\w+)@", text)) - set(values))
if missing:
    sys.exit(f"NOTICES.txt: no value for {', '.join(missing)}")
open(out, "w").write(re.sub(r"@(\w+)@", lambda m: values[m.group(1)], text))
PYEOF

echo "==> Trimming"
# What the app never uses: the GUI toolkit, the stdlib's own tests, IDLE,
# pip, headers, and the packages' test suites.
P="$RES/python"
rm -rf "$P/include" "$P/share" "$P/lib/pkgconfig" "$P/lib/"{itcl,tcl,tk,thread}* \
       "$P/lib/libtcl"* "$P/bin/"{idle,pydoc,pip,python3-config,python3.13-config}* \
       "$P/lib/python3.13/"{test,idlelib,tkinter,turtledemo,ensurepip} \
       "$P/lib/python3.13/lib-dynload/_tkinter"*.so \
       "$P/lib/python3.13/config-3.13-darwin"
rm -rf "$SITE"/{pip,pip-*.dist-info}
# essentia's wheel still carries Python 2 scripts no Python 3 can import,
# which would fail the (deliberately strict) compileall below.
rm -rf "$SITE/essentia/"{extractor,weka,essentia_extractor.py}
find "$SITE" -type d \( -name tests -o -name testing \) -path '*/numpy/*' -prune -exec rm -rf {} +
find "$P" "$RES/app" -name __pycache__ -type d -prune -exec rm -rf {} +

# Universal binaries carry an x86_64 half nobody runs.
"$PY" - "$APPDIR" <<'EOF'
import os, subprocess, sys
for root, _, files in os.walk(sys.argv[1]):
    for f in files:
        p = os.path.join(root, f)
        if os.path.islink(p):
            continue
        with open(p, "rb") as fh:
            if fh.read(4) not in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
                continue
        archs = subprocess.run(["lipo", "-archs", p], capture_output=True, text=True).stdout.split()
        if "arm64" in archs and len(archs) > 1:
            subprocess.run(["lipo", "-thin", "arm64", p, "-output", p], check=True)
EOF

# Bytecode is compiled now, because the app can't write it into a signed
# bundle (the launcher sets PYTHONDONTWRITEBYTECODE).  unchecked-hash: the
# .pyc is used as is, whatever the .py's mtime after copying.
"$PY" -m compileall -q -j0 --invalidation-mode unchecked-hash "$P/lib/python3.13" "$RES/app" >/dev/null

echo "==> Signing (ad hoc)"
# Inside out: every Mach-O, deepest first, then the bundle.
"$PY" - "$APPDIR" <<'EOF' | while IFS= read -r -d '' f; do codesign --force --sign - --timestamp=none "$f" 2>/dev/null; done
import os, sys
MAGIC = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}
found = []
for root, _, files in os.walk(sys.argv[1]):
    for f in files:
        p = os.path.join(root, f)
        if not os.path.islink(p):
            with open(p, "rb") as fh:
                if fh.read(4) in MAGIC:
                    found.append(p)
for p in sorted(found, key=lambda p: -p.count(os.sep)):
    sys.stdout.write(p + "\0")
EOF
codesign --force --sign - --timestamp=none "$APPDIR"
codesign --verify --strict --deep "$APPDIR"

echo "==> Self-test"
"$APPDIR/Contents/MacOS/DiscogsTool" --selftest
# The self-test must leave the bundle exactly as signed.
codesign --verify --strict --deep "$APPDIR" || { echo "error: the self-test changed the bundle" >&2; exit 1; }

du -sh "$APPDIR" | sed 's/^/    app: /'
[[ $MAKE_DMG == 1 ]] || exit 0

echo "==> DMG"
DIST="$ROOT/dist"
STAGE="$BUILD/dmg"
DMG="$DIST/DiscogsTool-$VERSION.dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE" "$DIST"
ditto "$APPDIR" "$STAGE/DiscogsTool.app"
ln -s /Applications "$STAGE/Applications"
cp "$HERE/Read Me First.txt" "$STAGE/"
# Built read-write first, to give the volume the app's icon: the icon file
# plus the "has custom icon" Finder flag (0x0400) on the volume's root.
RW="$BUILD/dmg-rw.dmg"
rm -f "$RW"
hdiutil create -quiet -volname "DiscogsTool $VERSION" -srcfolder "$STAGE" \
    -fs HFS+ -format UDRW "$RW"
MNT="$(mktemp -d)"
hdiutil attach -quiet -nobrowse -noautoopen -mountpoint "$MNT" "$RW"
cp "$HERE/VolumeIcon.icns" "$MNT/.VolumeIcon.icns"
xattr -wx com.apple.FinderInfo \
    0000000000000000040000000000000000000000000000000000000000000000 "$MNT"
hdiutil detach -quiet "$MNT"
hdiutil convert -quiet "$RW" -format ULMO -o "$DMG"
rm -rf "$STAGE" "$RW" "$MNT"
( cd "$DIST" && shasum -a 256 "$(basename "$DMG")" > "$(basename "$DMG").sha256" )
du -h "$DMG" | sed 's/^/    dmg: /'
cat "$DMG.sha256" | sed 's/^/    /'
