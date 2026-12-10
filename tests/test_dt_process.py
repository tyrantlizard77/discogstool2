"""Tests for dt_process — pure helper functions.

Covers:
  - get_possible_positions: position string variant generation
  - get_wav_regions: consecutive-marker region building
  - get_wav_regions_from_markers: ltxt-length-based region building
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import wave
from unittest.mock import MagicMock, patch

import pytest

# ── Load dt_process as a module (it has no .py extension) ────────────────────

_DT_PROCESS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dt_process"
)

_loader = importlib.machinery.SourceFileLoader("dt_process", _DT_PROCESS_PATH)
_spec   = importlib.util.spec_from_loader("dt_process", _loader)
dt_process = importlib.util.module_from_spec(_spec)
sys.modules["dt_process"] = dt_process
_loader.exec_module(dt_process)

get_possible_positions        = dt_process.get_possible_positions
get_wav_regions               = dt_process.get_wav_regions
get_wav_regions_from_markers  = dt_process.get_wav_regions_from_markers
ConversionException           = dt_process.ConversionException


# ─── get_possible_positions ───────────────────────────────────────────────────

class TestGetPossiblePositions:
    def test_basic_a1_includes_itself(self):
        result = get_possible_positions("A1")
        assert "A1" in result

    def test_a1_includes_a(self):
        """A1 might be stored as just A on Discogs."""
        result = get_possible_positions("A1")
        assert "A" in result

    def test_b1_includes_aa1(self):
        """B-side tracks may be written as AA on some labels."""
        result = get_possible_positions("B1")
        assert "AA1" in result or any("AA" in r for r in result)

    def test_a_includes_a1(self):
        """Pure side A might be stored as A1."""
        result = get_possible_positions("A")
        assert "A1" in result

    def test_includes_dot_variant(self):
        """Some releases use 'A1.' with a trailing dot."""
        result = get_possible_positions("A1")
        assert "A1." in result

    def test_returns_list(self):
        assert isinstance(get_possible_positions("A1"), list)

    def test_no_empty_strings(self):
        result = get_possible_positions("A1")
        assert all(r != "" for r in result)

    def test_b2_includes_itself(self):
        result = get_possible_positions("B2")
        assert "B2" in result

    def test_numeric_position(self):
        """Multi-digit numeric positions are handled correctly."""
        result = get_possible_positions("11")
        assert "11" in result

    def test_reversed_position_format(self):
        """Some releases use '1B' instead of 'B1'."""
        result = get_possible_positions("B1")
        assert "1B" in result


# ─── get_wav_regions ─────────────────────────────────────────────────────────

class TestGetWavRegions:
    """get_wav_regions(markers, rate, min_len) builds regions from consecutive markers."""

    RATE = 44100

    def test_basic_two_regions(self):
        # Three markers → two regions
        markers = [0, 44100 * 60, 44100 * 120]  # 0s, 60s, 120s at 44100
        regions = get_wav_regions(markers, self.RATE, min_len=10)
        assert len(regions) == 2

    def test_region_boundaries(self):
        markers = [0, 44100 * 60, 44100 * 120]
        regions = get_wav_regions(markers, self.RATE, min_len=10)
        assert regions[0] == (0, 44100 * 60)
        assert regions[1] == (44100 * 60, 44100 * 120)

    def test_min_len_filters_short_regions(self):
        # 1-second gap → duration 1.0 < min_len 30
        markers = [0, self.RATE, self.RATE + self.RATE * 120]
        regions = get_wav_regions(markers, self.RATE, min_len=30)
        # First region is 1s (too short), second is 120s (ok)
        assert len(regions) == 1
        assert regions[0] == (self.RATE, self.RATE + self.RATE * 120)

    def test_empty_markers_empty_regions(self):
        assert get_wav_regions([], self.RATE, min_len=10) == []

    def test_single_marker_no_regions(self):
        assert get_wav_regions([0], self.RATE, min_len=10) == []

    def test_all_short_returns_empty(self):
        # All gaps are 1 second → below min_len=30
        markers = [i * self.RATE for i in range(5)]
        regions = get_wav_regions(markers, self.RATE, min_len=30)
        assert regions == []

    def test_returns_list_of_tuples(self):
        markers = [0, self.RATE * 60, self.RATE * 120]
        regions = get_wav_regions(markers, self.RATE, min_len=10)
        for r in regions:
            assert isinstance(r, tuple)
            assert len(r) == 2


# ─── get_wav_regions_from_markers ─────────────────────────────────────────────

class TestGetWavRegionsFromMarkers:
    """get_wav_regions_from_markers builds regions from ltxt-style marker dicts."""

    RATE = 44100

    def _marker(self, position, length):
        return {"position": position, "length": length}

    def test_basic_region(self):
        markers = [self._marker(0, self.RATE * 60)]
        regions = get_wav_regions_from_markers(markers, self.RATE * 120, self.RATE, min_len=10)
        assert len(regions) == 1
        assert regions[0] == (0, self.RATE * 60)

    def test_multiple_regions(self):
        markers = [
            self._marker(0, self.RATE * 60),
            self._marker(self.RATE * 60, self.RATE * 90),
        ]
        regions = get_wav_regions_from_markers(markers, self.RATE * 200, self.RATE, min_len=10)
        assert len(regions) == 2

    def test_min_len_filtering(self):
        markers = [
            self._marker(0, self.RATE * 5),    # 5s — too short
            self._marker(self.RATE * 5, self.RATE * 60),  # 60s — ok
        ]
        regions = get_wav_regions_from_markers(markers, self.RATE * 70, self.RATE, min_len=30)
        assert len(regions) == 1

    def test_zero_length_marker_skipped(self):
        markers = [{"position": 0, "length": 0}]
        regions = get_wav_regions_from_markers(markers, self.RATE * 60, self.RATE, min_len=10)
        assert regions == []

    def test_missing_length_key_skipped(self):
        """Markers without a 'length' key have implicit length 0 and are skipped."""
        markers = [{"position": 0}]  # no 'length' key
        regions = get_wav_regions_from_markers(markers, self.RATE * 60, self.RATE, min_len=10)
        assert regions == []

    def test_empty_markers_returns_empty(self):
        regions = get_wav_regions_from_markers([], self.RATE * 60, self.RATE, min_len=10)
        assert regions == []

    def test_region_end_is_start_plus_length(self):
        start  = self.RATE * 10
        length = self.RATE * 50
        markers = [self._marker(start, length)]
        regions = get_wav_regions_from_markers(markers, self.RATE * 200, self.RATE, min_len=10)
        assert regions[0] == (start, start + length)


# ─── peak normalisation ───────────────────────────────────────────────────────
#
# Every WAV/FLAC track is peak-normalised with normalize(-audio), then encoded
# by ffmpeg.  This is what dt_process did before 8a627c4 (2026-01-01) made
# two-pass EBU R128 loudnorm the default; that change was reverted on
# 2026-12-10 because it didn't work in practice.

def _ran(returncode: int = 0, stderr: str = "") -> MagicMock:
    result = MagicMock()
    result.returncode, result.stdout, result.stderr = returncode, "", stderr
    return result


class TestNormalizePeak:
    def test_runs_normalize_in_peak_mode(self):
        with patch("shutil.which", side_effect=lambda exe: "/usr/bin/" + exe), \
             patch("subprocess.run", return_value=_ran()) as run:
            dt_process.normalize_peak("/tmp/in.wav")
        assert run.call_args[0][0] == \
            ["normalize-audio", "-q", "-T", "1.5", "--peak", "/tmp/in.wav"]

    def test_homebrew_name(self):
        """Homebrew calls the same program `normalize`."""
        with patch("shutil.which",
                   side_effect=lambda exe: "/opt/homebrew/bin/normalize"
                   if exe == "normalize" else None), \
             patch("subprocess.run", return_value=_ran()) as run:
            dt_process.normalize_peak("/tmp/in.wav")
        assert run.call_args[0][0][0] == "normalize"

    def test_missing_utility_raises(self):
        with patch("shutil.which", return_value=None):
            with pytest.raises(ConversionException, match="missing normalize utility"):
                dt_process.normalize_peak("/tmp/in.wav")

    def test_failure_raises(self):
        with patch("shutil.which", side_effect=lambda exe: "/usr/bin/" + exe), \
             patch("subprocess.run", return_value=_ran(returncode=1)):
            with pytest.raises(ConversionException, match="Normalization failed"):
                dt_process.normalize_peak("/tmp/in.wav")

    def test_error_output_with_exit_0_raises(self):
        with patch("shutil.which", side_effect=lambda exe: "/usr/bin/" + exe), \
             patch("subprocess.run", return_value=_ran(
                 stderr="normalize: this is not a PCM WAV file\n")):
            with pytest.raises(ConversionException, match="not a PCM WAV file"):
                dt_process.normalize_peak("/tmp/in.wav")


def _tone_wav(path: str, amplitude: float, bits: int = 16, rate: int = 44100,
              seconds: float = 2.0) -> None:
    """A plain-PCM stereo 440 Hz tone at `amplitude` of full scale."""
    import math
    width = bits // 8
    peak = (1 << (bits - 1)) - 1
    frames = bytearray()
    for i in range(int(rate * seconds)):
        v = int(amplitude * peak * math.sin(2 * math.pi * 440 * i / rate))
        b = v.to_bytes(width, "little", signed=True)
        frames += b + b
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def _max_volume_db(path: str) -> float:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", path,
                          "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stderr
    return float(re.search(r"max_volume: (-?[\d.]+) dB", out).group(1))


_have_normalize = bool(shutil.which("normalize") or shutil.which("normalize-audio"))


@pytest.mark.skipif(not (_have_normalize and shutil.which("ffmpeg")),
                    reason="needs normalize and ffmpeg")
class TestNormalizePeakReal:
    @pytest.fixture(autouse=True)
    def _config(self, tmp_path):
        dt_process.worker_config = {"tmpdir": str(tmp_path), "verbose": False}
        self.tmp = tmp_path

    def test_brings_peak_to_full_scale(self):
        wav = str(self.tmp / "quiet.wav")
        _tone_wav(wav, 0.1)                       # −20 dBFS
        dt_process.normalize_peak(wav)
        assert _max_volume_db(wav) > -0.5

    def test_unreadable_file_raises(self):
        """normalize exits 0 when it can't read a file; that must not pass
        as success, or the track is encoded un-normalised without a word."""
        src = str(self.tmp / "src.wav")
        _tone_wav(src, 0.1, bits=24)
        ext = str(self.tmp / "extensible.wav")   # ffmpeg: 24-bit → 0xFFFE header
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", src, "-c:a", "pcm_s24le", ext], check=True)
        assert struct.unpack("<H", _riff_chunks(ext)[b"fmt "][:2])[0] == 0xFFFE
        with pytest.raises(ConversionException, match="Normalization failed"):
            dt_process.normalize_peak(ext)


class TestProcessWavFile:
    @pytest.fixture(autouse=True)
    def _config(self, tmp_path):
        dt_process.worker_config = {"tmpdir": str(tmp_path), "verbose": False,
                                    "format": "alac"}

    @pytest.mark.parametrize("fmt,codec", [("alac", "alac"), ("aiff", "pcm_s16be")])
    def test_peak_normalises_then_encodes(self, fmt, codec):
        dt_process.worker_config["format"] = fmt
        order = []
        with patch.object(dt_process, "normalize_peak",
                          side_effect=lambda p: order.append(("peak", p))), \
             patch("subprocess.call",
                   side_effect=lambda cmd: order.append(("ffmpeg", cmd)) or 0), \
             patch.object(dt_process, "process_file"):
            dt_process.process_wav_file("/tmp/track.wav", "/out", None, False)

        assert [step for step, _ in order] == ["peak", "ffmpeg"]
        assert order[0][1] == "/tmp/track.wav"
        cmd = order[1][1]
        assert cmd[0] == "ffmpeg"
        assert cmd[cmd.index("-acodec") + 1] == codec
        assert cmd[cmd.index("-ar") + 1] == "44100"

    def test_never_uses_loudnorm(self):
        cmds = []
        with patch.object(dt_process, "normalize_peak"), \
             patch("subprocess.call", side_effect=lambda cmd: cmds.append(cmd) or 0), \
             patch("subprocess.run") as run, \
             patch.object(dt_process, "process_file"):
            dt_process.process_wav_file("/tmp/track.wav", "/out", None, False)
        run.assert_not_called()
        # No audio filter at all: the level change is normalize's alone.
        assert not any("-af" in cmd or "-filter:a" in cmd for cmd in cmds)
        assert not hasattr(dt_process, "normalize_loudnorm")

    def test_copy_normalises_a_copy_not_the_original(self):
        with patch.object(dt_process, "copy_to_tmp", return_value="/tmp/copy.wav"), \
             patch.object(dt_process, "normalize_peak") as peak, \
             patch("subprocess.call", return_value=0), \
             patch.object(dt_process, "process_file"):
            dt_process.process_wav_file("/music/orig.wav", "/out", None, True)
        peak.assert_called_once_with("/tmp/copy.wav")

    def test_encoding_failure_raises(self):
        with patch.object(dt_process, "normalize_peak"), \
             patch("subprocess.call", return_value=1), \
             patch.object(dt_process, "process_file"):
            with pytest.raises(ConversionException, match="Encoding failed"):
                dt_process.process_wav_file("/tmp/track.wav", "/out", None, False)

    def test_no_legacy_normalize_flag(self):
        """Peak is the only mode, so the switch back to it went too."""
        with pytest.raises(SystemExit):
            dt_process.parser.parse_args(["-o", "/out", "--legacy-normalize", "x.wav"])


# ─── split_wav_file: the fallback cascade ─────────────────────────────────────
#
# split_wav_file tries six strategies in order until the region count matches
# the Discogs track count: smpl loops (≥30s then ≥6s), ltxt markers (≥30s then
# ≥6s), and raw cue positions (≥30s then ≥6s). Picking the wrong one silently
# produces wrong track boundaries — an album split in the wrong places, which
# you only notice on playback. None of this was covered.

RATE = 44100


def _sec(n):
    """Seconds → samples."""
    return int(n * RATE)


def _release(total_tracks, positions=None):
    rel = MagicMock()
    rel.getTotalTracks.return_value = total_tracks
    rel.getId.return_value = 999
    positions = positions or [f"A{i+1}" for i in range(total_tracks)]
    tracks = []
    for p in positions:
        t = MagicMock()
        t.__getitem__ = MagicMock(side_effect=lambda k, _p=p: _p if k == "position" else "")
        tracks.append(t)
    rel.getTrack.side_effect = lambda i: tracks[i]
    rel.__str__ = lambda self: "Fake Release"
    return rel


def _run_split(tmp_path, *, total_tracks, loops=(), markerslist=(), markers=(),
               file_len_s=600, positions=None):
    """Drive split_wav_file with controlled marker data and capture the writes."""
    rdata = [0] * _sec(file_len_s)
    read_ret = (RATE, rdata, 16, list(markers), list(markerslist), list(loops))
    written = []

    def fake_write(filename, rate, data, bitrate=None):
        written.append((filename, len(data)))

    with patch.object(dt_process.client_interface, "DiscogsRelease",
                      return_value=_release(total_tracks, positions)), \
         patch.object(dt_process.wavfile, "read", return_value=read_ret), \
         patch.object(dt_process.wavfile, "write", side_effect=fake_write):
        created = dt_process.split_wav_file("in.wav", str(tmp_path), 999)
    return created, written


class TestSplitFallbackCascade:
    def test_smpl_loops_used_when_they_match(self, tmp_path):
        loops = [[_sec(0), _sec(300)], [_sec(300), _sec(600)]]
        created, written = _run_split(tmp_path, total_tracks=2, loops=loops)
        assert len(created) == 2
        assert [n for _, n in written] == [_sec(300), _sec(300)]

    def test_short_loops_ignored_at_30s_but_kept_at_6s(self, tmp_path):
        """A sub-30s track must still be found by the second pass."""
        loops = [[_sec(0), _sec(10)], [_sec(10), _sec(20)]]
        created, _ = _run_split(tmp_path, total_tracks=2, loops=loops,
                                file_len_s=20)
        assert len(created) == 2

    def test_loops_under_six_seconds_never_used(self, tmp_path):
        """Sub-6s blips are noise between takes, not tracks."""
        loops = [[_sec(0), _sec(2)], [_sec(2), _sec(4)]]
        with pytest.raises(ConversionException, match="Region count mismatch"):
            _run_split(tmp_path, total_tracks=2, loops=loops, file_len_s=4)

    def test_falls_through_to_ltxt_markers(self, tmp_path):
        """No usable loops → ltxt lengths decide the regions."""
        markerslist = [{"position": _sec(0),   "length": _sec(200)},
                       {"position": _sec(200), "length": _sec(200)}]
        created, written = _run_split(tmp_path, total_tracks=2,
                                      markerslist=markerslist)
        assert len(created) == 2
        assert [n for _, n in written] == [_sec(200), _sec(200)]

    def test_falls_through_to_cue_positions(self, tmp_path):
        """No loops and no ltxt lengths → consecutive cue positions."""
        markers = [_sec(200), _sec(400)]
        created, written = _run_split(tmp_path, total_tracks=3, markers=markers)
        assert len(created) == 3
        # 0 and file_length are appended as implicit boundaries
        assert [n for _, n in written] == [_sec(200), _sec(200), _sec(200)]

    def test_loops_win_over_markers_when_both_present(self, tmp_path):
        """smpl loops are tried first and must take precedence."""
        loops = [[_sec(0), _sec(300)], [_sec(300), _sec(600)]]
        markerslist = [{"position": _sec(0), "length": _sec(100)},
                       {"position": _sec(100), "length": _sec(100)}]
        _, written = _run_split(tmp_path, total_tracks=2, loops=loops,
                                markerslist=markerslist)
        assert [n for _, n in written] == [_sec(300), _sec(300)]

    def test_mismatch_raises_with_both_counts(self, tmp_path):
        loops = [[_sec(0), _sec(300)]]
        with pytest.raises(ConversionException) as exc:
            _run_split(tmp_path, total_tracks=4, loops=loops)
        msg = str(exc.value)
        assert "1 regions" in msg and "4 tracks" in msg

    def test_no_markers_at_all_raises(self, tmp_path):
        with pytest.raises(ConversionException, match="Region count mismatch"):
            _run_split(tmp_path, total_tracks=2)

    def test_duplicate_positions_rejected(self, tmp_path):
        """Two tracks at the same position would overwrite one another."""
        loops = [[_sec(0), _sec(300)], [_sec(300), _sec(600)]]
        with pytest.raises(ConversionException, match="dupe pos"):
            _run_split(tmp_path, total_tracks=2, loops=loops,
                       positions=["A1", "A1"])

    def test_output_filenames_use_release_and_position(self, tmp_path):
        loops = [[_sec(0), _sec(300)], [_sec(300), _sec(600)]]
        _, written = _run_split(tmp_path, total_tracks=2, loops=loops,
                                positions=["A1", "B2"])
        names = [os.path.basename(f) for f, _ in written]
        assert names == ["999.A1.wav", "999.B2.wav"]

    def test_returned_tuples_describe_each_track(self, tmp_path):
        loops = [[_sec(0), _sec(300)], [_sec(300), _sec(600)]]
        created, _ = _run_split(tmp_path, total_tracks=2, loops=loops)
        for track, path, ext, copy in created:
            assert ext == "wav"
            assert copy is False
            assert path.endswith(".wav")

    def test_regions_are_contiguous_and_ordered(self, tmp_path):
        """Sliced audio must cover the file in order, with no overlap."""
        loops = [[_sec(0), _sec(200)], [_sec(200), _sec(400)],
                 [_sec(400), _sec(600)]]
        _, written = _run_split(tmp_path, total_tracks=3, loops=loops)
        assert sum(n for _, n in written) == _sec(600)


# ─── decode_flac: ffmpeg in place of the flac binary ─────────────────────────
#
# The app bundle ships one audio binary, ffmpeg, so pre-split .flac tracks are
# decoded with it rather than `flac -d`.  The intermediate WAV must carry the
# same samples flac produced: a 24-bit rip silently written as 16-bit (ffmpeg's
# WAV default) would lose the extra resolution before loudnorm ever saw it.



def _riff_chunks(path: str) -> dict[bytes, bytes]:
    """The chunks of a RIFF/WAVE file, by id.  Handles WAVE_FORMAT_EXTENSIBLE,
    which `wave` can't read on 3.9 and flac writes for 24-bit audio."""
    with open(path, "rb") as f:
        data = f.read()
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    chunks, pos = {}, 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        chunks[cid] = data[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)
    return chunks


def _pcm_format(path: str) -> tuple[int, int, int]:
    """(channels, sample rate, bits per sample) from the fmt chunk."""
    fmt = _riff_chunks(path)[b"fmt "]
    channels, rate = struct.unpack("<HI", fmt[2:8])
    bits = struct.unpack("<H", fmt[14:16])[0]
    return channels, rate, bits


def _write_noise_wav(path: str, bits: int, channels: int, rate: int,
                     seconds: float = 0.5) -> None:
    rng = random.Random(bits * 1000 + channels * 100 + rate)
    width = bits // 8
    lo, hi = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    frames = bytearray()
    for _ in range(int(rate * seconds) * channels):
        frames += rng.randint(lo, hi).to_bytes(width, "little", signed=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


_have_codecs = shutil.which("ffmpeg") and shutil.which("flac")


@pytest.mark.skipif(not _have_codecs, reason="needs the ffmpeg and flac binaries")
class TestDecodeFlac:
    @pytest.fixture(autouse=True)
    def _tmpdir(self, tmp_path):
        dt_process.worker_config = {"tmpdir": str(tmp_path), "verbose": False}
        self.tmp = tmp_path

    def _flac(self, bits: int, channels: int, rate: int) -> str:
        src = str(self.tmp / f"src_{bits}_{channels}_{rate}.wav")
        _write_noise_wav(src, bits, channels, rate)
        out = src[:-4] + ".flac"
        subprocess.run(["flac", "--silent", "-f", "-o", out, src], check=True)
        return out

    @pytest.mark.parametrize("bits,channels,rate", [
        (16, 2, 44100),
        (24, 2, 96000),
        (24, 2, 44100),
        (16, 1, 48000),
    ])
    def test_matches_flac_binary(self, bits, channels, rate):
        """ffmpeg's WAV has exactly the samples and format `flac -d` gives."""
        flac = self._flac(bits, channels, rate)
        reference = str(self.tmp / "reference.wav")
        subprocess.run(["flac", "--silent", "-f", "-d", "-o", reference, flac],
                       check=True)

        decoded = dt_process.decode_flac(flac)

        assert _pcm_format(decoded) == _pcm_format(reference) == (channels, rate, bits)
        assert _riff_chunks(decoded)[b"data"] == _riff_chunks(reference)[b"data"]

    @pytest.mark.parametrize("bits,channels,rate", [
        (16, 2, 44100), (24, 2, 44100), (16, 2, 96000), (24, 2, 96000), (16, 1, 48000),
    ])
    def test_plain_pcm_header(self, bits, channels, rate):
        """Format tag 1, not WAVE_FORMAT_EXTENSIBLE (0xFFFE), which flac and
        ffmpeg write for 24-bit or > 48 kHz and normalize 0.7.7 can't read."""
        fmt = _riff_chunks(dt_process.decode_flac(self._flac(bits, channels, rate)))[b"fmt "]
        assert struct.unpack("<H", fmt[:2])[0] == 1

    @pytest.mark.skipif(not (shutil.which("normalize") or shutil.which("normalize-audio")),
                        reason="needs normalize")
    @pytest.mark.parametrize("bits,rate", [(16, 44100), (24, 96000)])
    def test_decoded_flac_is_peak_normalised(self, bits, rate):
        """End to end: the WAV decode_flac writes is one normalize can read."""
        wav = dt_process.decode_flac(self._quiet_flac(bits, rate))
        dt_process.normalize_peak(wav)
        assert _max_volume_db(wav) > -0.5

    def _quiet_flac(self, bits: int, rate: int) -> str:
        src = str(self.tmp / f"quiet_{bits}_{rate}.wav")
        _tone_wav(src, 0.1, bits=bits, rate=rate)
        out = src[:-4] + ".flac"
        subprocess.run(["flac", "--silent", "-f", "-o", out, src], check=True)
        return out

    def test_does_not_call_the_flac_binary(self):
        flac = self._flac(16, 2, 44100)
        real = {name: getattr(subprocess, name) for name in ("call", "run", "Popen")}
        seen = []

        def spy(fn):
            def wrapper(cmd, *a, **kw):
                seen.append(os.path.basename(cmd[0]))
                return fn(cmd, *a, **kw)
            return wrapper

        with patch("subprocess.call", spy(real["call"])), \
             patch("subprocess.run", spy(real["run"])), \
             patch("subprocess.Popen", spy(real["Popen"])):
            dt_process.decode_flac(flac)
        assert seen and "flac" not in seen

    def test_corrupt_file_raises(self):
        bad = str(self.tmp / "bad.flac")
        with open(bad, "wb") as f:
            f.write(b"fLaC" + b"\0" * 64)
        with pytest.raises(ConversionException):
            dt_process.decode_flac(bad)


class TestFlacWavCodec:
    @pytest.mark.parametrize("bits,codec", [
        (8, "pcm_s16le"), (12, "pcm_s16le"), (16, "pcm_s16le"),
        (20, "pcm_s24le"), (24, "pcm_s24le"), (32, "pcm_s32le"),
    ])
    def test_container_holds_every_bit(self, bits, codec):
        assert dt_process._flac_wav_codec(bits) == codec
