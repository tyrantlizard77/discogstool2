"""DiscogsTool.app's self-test:  DiscogsTool.app/Contents/MacOS/DiscogsTool --selftest

build_app.sh runs it on every build and fails the build if it fails.  It
checks the bundle the way the app uses it, through the launcher's
environment, in a throwaway HOME, with HTTP(S) pointed at a closed port, so
nothing is read from or written to the real ~/.discogstool or the network:

- the libraries load: essentia (with the TempoCNN input stage), onnxruntime
  and the bundled TempoCNN model, Pillow with Raqm, PyObjC/rumps, and the
  rest of requirements.txt;
- ffmpeg and normalize are the bundle's own, and dt_process's own functions
  peak-normalise a WAV, encode AIFF and ALAC, and decode a 24-bit FLAC;
- a real `dt_label --preview` subprocess draws a label from a seeded cache,
  with Devanagari in a title, so it fails if shaping is lost in the child.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback
import wave

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENTS = os.path.dirname(os.path.dirname(APP))
sys.path.insert(0, APP)

_failures: list = []


def check(name):
    def run(fn):
        try:
            detail = fn()
            print(f"  ok    {name}" + (f": {detail}" if detail else ""))
        except Exception as e:
            _failures.append(name)
            print(f"  FAIL  {name}: {e}")
            traceback.print_exc(limit=3)
        return fn
    return run


def _load(name):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(APP, name))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def _tone(path, rate=44100, bits=16, seconds=1.0, level=0.25):
    width = bits // 8
    peak = (1 << (bits - 1)) - 1
    frames = bytearray()
    for i in range(int(rate * seconds)):
        v = int(level * peak * math.sin(2 * math.pi * 440 * i / rate))
        sample = v.to_bytes(width, "little", signed=True)
        frames += sample + sample
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def _peak16(path):
    with wave.open(path) as w:
        assert w.getsampwidth() == 2, w.getsampwidth()
        data = w.readframes(w.getnframes())
    return max(abs(s) for (s,) in struct.iter_unpack("<h", data))


def main() -> int:
    work = tempfile.mkdtemp(prefix="dt-selftest-")
    home = os.path.join(work, "home")
    os.makedirs(home)
    os.environ["HOME"] = home
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        os.environ[var] = "http://127.0.0.1:9"
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)
    print(f"DiscogsTool self-test ({sys.executable})")

    @check("bundled Python")
    def _():
        assert sys.executable.startswith(CONTENTS), sys.executable
        assert sys.version_info[:2] == (3, 13), sys.version
        return sys.version.split()[0]

    @check("ffmpeg and normalize are the bundle's")
    def _():
        for tool in ("ffmpeg", "normalize"):
            found = shutil.which(tool)
            assert found and found.startswith(CONTENTS), f"{tool} -> {found}"

    @check("icons")
    def _():
        icns = os.path.join(CONTENTS, "Resources", "AppIcon.icns")
        assert os.path.getsize(icns) > 10_000, icns
        from PIL import Image
        with Image.open(os.path.join(APP, "icons", "menubar.tiff")) as img:
            assert img.n_frames == 2, img.n_frames

    @check("libraries load")
    def _():
        for name in ("brother_ql", "discogs_client", "flask", "mutagen", "qrcode",
                     "requests", "AppKit", "rumps",
                     "beatport", "client_interface", "libtags", "util"):
            importlib.import_module(name)
        import numpy
        return f"numpy {numpy.__version__}"

    @check("essentia with TempoCNN's input stage")
    def _():
        import essentia.standard as es
        assert hasattr(es, "TensorflowInputTempoCNN")
        assert hasattr(es, "RhythmExtractor2013")

    @check("TempoCNN model on onnxruntime")
    def _():
        import beatport
        import essentia.standard as es
        model = beatport._load_tempocnn(es)
        assert model is not None, "model didn't load"
        import onnxruntime
        return f"onnxruntime {onnxruntime.__version__}"

    @check("Pillow shapes complex scripts (Raqm + FriBiDi)")
    def _():
        from PIL import features
        assert features.check("raqm"), "Raqm unavailable: libfribidi not found"
        return features.version("fribidi")

    dt_process = None

    @check("dt_process: peak-normalise and encode AIFF and ALAC")
    def _():
        nonlocal dt_process
        import mutagen
        dt_process = _load("dt_process")
        src = os.path.join(work, "tone.wav")
        _tone(src)
        dt_process.normalize_peak(src)
        assert _peak16(src) > 32000, _peak16(src)
        for fmt in ("aiff", "alac"):
            cfg = dt_process.FORMAT_CONFIG[fmt]
            out = os.path.join(work, "out" + cfg["ext"])
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-i", src, "-acodec", cfg["codec"], "-sample_fmt",
                            cfg["sample_fmt"], "-ar", "44100", *cfg["extra_flags"], out],
                           check=True)
            info = mutagen.File(out).info
            assert info.sample_rate == 44100 and round(info.length) == 1, (fmt, info)

    @check("dt_process: decode a 24-bit/96 kHz FLAC")
    def _():
        assert dt_process is not None, "dt_process didn't load"
        src = os.path.join(work, "hi.wav")
        _tone(src, rate=96000, bits=24, seconds=0.5)
        flac = os.path.join(work, "hi.flac")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", src, "-c:a", "flac", flac], check=True)
        dt_process.worker_config["tmpdir"] = work
        out = dt_process.decode_flac(flac)
        with wave.open(src) as a, wave.open(out) as b:
            assert (b.getsampwidth(), b.getframerate()) == (3, 96000)
            assert a.readframes(a.getnframes()) == b.readframes(b.getnframes())
        dt_process.normalize_peak(out)

    @check("dt_label --preview in a subprocess")
    def _():
        import database
        rid = 1
        database.DiscogsDatabase().put(f"release-{rid}", {
            "id": rid, "title": "Self-Test", "year": 2026, "country": "US",
            "artists": [{"name": "DiscogsTool", "anv": "", "id": 1}],
            "labels": [{"name": "Test Label", "catno": "TEST001"}],
            "formats": [{"name": "Vinyl", "qty": "1"}],
            "styles": [], "genres": [], "extraartists": [], "images": [],
            "tracklist": [
                {"position": "A1", "type_": "track", "duration": "5:00",
                 "title": "Opening", "extraartists": []},
                {"position": "B1", "type_": "track", "duration": "6:00",
                 "title": "राग यमन", "extraartists": []},
            ]})
        outdir = os.path.join(work, "preview")
        os.makedirs(outdir)
        r = subprocess.run([sys.executable, os.path.join(APP, "dt_label"), str(rid),
                            "--preview", "--no-bpm", "-o", outdir],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "shap" not in r.stderr.lower(), r.stderr
        pngs = [f for f in os.listdir(outdir) if f.endswith(".png")]
        assert pngs, f"no preview written: {r.stdout}{r.stderr}"
        from PIL import Image
        img = Image.open(os.path.join(outdir, pngs[0])).convert("L")
        ink = sum(img.histogram()[:128])
        assert ink > 1000, f"label is nearly blank ({ink} dark pixels)"
        return f"{img.size[0]}x{img.size[1]}"

    shutil.rmtree(work, ignore_errors=True)
    if _failures:
        print(f"\nself-test FAILED: {', '.join(_failures)}")
        return 1
    print("\nself-test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
