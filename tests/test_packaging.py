"""Keep the app build (packaging/) in step with the code it ships.

The bundle's ffmpeg is built with only the components dt_process uses, its
packages come from a hash-pinned lock, and its launcher has its own list of
tools.  Each of those is a second copy of something in the code, so these
tests fail when the code changes and the copy doesn't.  The bundle itself is
checked by packaging/selftest.py, which build_app.sh runs.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import re
import sys

import pytest

import app_core

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGING = os.path.join(ROOT, "packaging")


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _ff(kind):
    m = re.search(rf'^FF_{kind}="([^"]*)"', _read("packaging", "build_app.sh"), re.M)
    assert m, kind
    return set(m.group(1).split(","))


@pytest.fixture(scope="module")
def dt_process():
    if "dt_process" in sys.modules:
        return sys.modules["dt_process"]
    loader = importlib.machinery.SourceFileLoader("dt_process", os.path.join(ROOT, "dt_process"))
    spec = importlib.util.spec_from_loader("dt_process", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestFfmpegRecipe:
    def test_output_codecs_are_built(self, dt_process):
        for fmt in dt_process.FORMAT_CONFIG.values():
            assert fmt["codec"] in _ff("ENCODERS")

    def test_output_containers_are_built(self, dt_process):
        # ffmpeg picks the muxer from the extension: .aiff -> aiff, .m4a -> ipod
        muxer = {".aiff": "aiff", ".m4a": "ipod"}
        for fmt in dt_process.FORMAT_CONFIG.values():
            assert muxer[fmt["ext"]] in _ff("MUXERS")

    def test_every_flac_decode_depth_is_built(self, dt_process):
        """decode_flac writes raw PCM with `-c:a pcm_sNNle -f sNNle`; the
        muxer behind -f sNNle is named pcm_sNNle in configure."""
        for bits in (8, 16, 20, 24, 32):
            codec = dt_process._flac_wav_codec(bits)
            assert codec in _ff("ENCODERS")
            assert codec in _ff("MUXERS")

    def test_inputs_are_decoded(self):
        assert {"wav", "flac"} <= _ff("DEMUXERS")
        assert {"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "flac"} <= _ff("DECODERS")

    def test_lgpl_only(self):
        script = _read("packaging", "build_app.sh")
        assert "--enable-gpl" not in script and "--enable-nonfree" not in script


class TestLock:
    @staticmethod
    def _names(text):
        out = set()
        for line in text.splitlines():
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if m:
                out.add(re.sub(r"[-_.]+", "-", m.group(1)).lower())
        return out

    def test_every_requirement_is_locked(self):
        """The lock is resolved for the bundle (macOS, Python 3.13), so every
        requirement whose marker holds there must be in it."""
        Marker = pytest.importorskip("packaging.markers").Marker
        locked = self._names(_read("packaging", "requirements-app.lock"))
        for line in _read("requirements.txt").splitlines():
            req, _, marker = line.partition(";")
            if not req.strip() or req.startswith("#"):
                continue
            if marker and not Marker(marker.strip()).evaluate(
                    {"sys_platform": "darwin", "python_version": "3.13"}):
                continue
            name = self._names(req.strip()).pop()
            assert name in locked, f"{name} is in requirements.txt but not the lock: " \
                                   "run packaging/lock_requirements.sh"

    def test_every_entry_is_pinned_with_a_hash(self):
        text = _read("packaging", "requirements-app.lock")
        entries = re.findall(r"^(\S+)==(\S+) \\\n    --hash=sha256:([0-9a-f]{64})$", text, re.M)
        assert len(entries) == len(self._names(text))


class TestPins:
    def test_hashes_look_like_sha256(self):
        pins = dict(re.findall(r'^(\w+_SHA256)="([^"]*)"', _read("packaging", "pins.sh"), re.M))
        assert set(pins) == {"PBS_SHA256", "PBS_FULL_SHA256", "FFMPEG_SHA256",
                             "NORMALIZE_SHA256", "FRIBIDI_SHA256"}
        for value in pins.values():
            assert re.fullmatch(r"[0-9a-f]{64}", value)

    def test_bundled_python_matches_the_lock(self):
        assert 'PBS_VERSION="3.13.' in _read("packaging", "pins.sh")


class TestNotices:
    def test_every_placeholder_has_a_value(self):
        """build_app.sh fills NOTICES.txt from the pins; a typo would stop
        the build, so catch it here first."""
        names = set(re.findall(r"@(\w+)@", _read("packaging", "NOTICES.txt")))
        pins = set(re.findall(r"^(\w+)=", _read("packaging", "pins.sh"), re.M))
        assert names - pins == {"VERSION"}

    def test_every_native_component_is_named(self):
        text = _read("packaging", "NOTICES.txt")
        for pin in ("@FFMPEG_URL@", "@NORMALIZE_URL@", "@FRIBIDI_URL@", "@PBS_URL@"):
            assert pin in text


class TestLauncher:
    def test_tools_match_the_menu_app(self):
        """The launcher dispatches on these names; the menu app links them."""
        m = re.search(r"TOOLS\[\] = \{([^}]*)\}", _read("packaging", "launcher.c"))
        tools = tuple(re.findall(r'"(\w+)"', m.group(1)))
        assert tools == app_core.CLI_TOOLS
        for tool in tools:
            assert os.path.exists(os.path.join(ROOT, tool))

    def test_launcher_name_matches(self):
        assert re.search(rf'"CFBundleExecutable": "{app_core.LAUNCHER_NAME}"',
                         _read("packaging", "build_app.sh"))

    def test_version_is_a_plain_release_number(self):
        assert app_core.parse_version(app_core.APP_VERSION) is not None


class TestBundleContents:
    def test_runtime_files_are_shipped(self):
        """build_app.sh copies an explicit list; everything the scripts load
        at run time must be on it."""
        script = _read("packaging", "build_app.sh")
        for needed in ("settings.html", "models/LICENSE", ":(glob)models/*.onnx",
                       "packaging/selftest.py", ":(glob)*.py"):
            assert needed in script
        for tool in ("dt_app", "dt_server") + app_core.CLI_TOOLS:
            assert re.search(rf"\b{tool}\b", script.split("git ls-files", 1)[1].split("rsync", 1)[0])


class TestIcons:
    def test_app_icon_is_in_the_bundle(self):
        script = _read("packaging", "build_app.sh")
        assert '"CFBundleIconFile": "AppIcon"' in script
        assert "AppIcon.icns" in script
        assert os.path.getsize(os.path.join(PACKAGING, "AppIcon.icns")) > 10_000

    def test_dmg_has_a_volume_icon(self):
        assert 'VolumeIcon.icns" "$MNT/.VolumeIcon.icns"' in _read("packaging", "build_app.sh")

    def test_app_icon_is_opaque(self):
        """macOS 26+ puts an app icon with any transparency in a grey frame;
        opaque full-canvas art gets the system's own mask instead."""
        from PIL import Image
        with Image.open(os.path.join(PACKAGING, "AppIcon.icns")) as img:
            for w, h, scale in img.info["sizes"]:
                img.size = (w, h)
                img.load(scale=scale)
                alpha = img.convert("RGBA").getchannel("A").getextrema()
                assert alpha == (255, 255), (w, h, scale)

    def test_volume_icon_keeps_the_rounded_tile(self):
        from PIL import Image
        with Image.open(os.path.join(PACKAGING, "VolumeIcon.icns")) as img:
            assert img.convert("RGBA").getchannel("A").getextrema()[0] == 0

    def test_menubar_icon_is_shipped(self):
        assert "icons/menubar.tiff" in _read("packaging", "build_app.sh")

    def test_menubar_icon_is_a_template(self):
        """macOS tints a template by its alpha alone, so every visible pixel
        must be black, and it has 1x and 2x representations."""
        from PIL import Image
        with Image.open(os.path.join(ROOT, "icons", "menubar.tiff")) as img:
            sizes = set()
            for frame in range(img.n_frames):
                img.seek(frame)
                rgba = img.convert("RGBA")
                sizes.add(rgba.size)
                black = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
                black.paste(rgba, (0, 0), rgba)           # visible pixels only
                assert all(black.getchannel(c).getextrema() == (0, 0) for c in "RGB")
                assert rgba.getchannel("A").getextrema()[1] == 255
        assert sizes == {(20, 20), (40, 40)}
