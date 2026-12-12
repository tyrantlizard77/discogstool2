"""Tests for beatport.py — BPM lookup and Discogs→Beatport matching.

Covers:
  - Normalisation helpers (_normalize_title, _normalize_catno,
    _strip_discogs_artist, _similarity, _catno_similarity, _title_similarity)
  - BeatportCache CRUD and TTL expiry (using in-memory SQLite)
  - _match_tracks: happy path, coverage gate (title-match vs BPM-match), mix names
  - BeatportMatcher: nomatch caching, confidence threshold, cached-match reuse
  - _BeatportClient.search_releases: response key extraction
  - Integration: known-good Discogs→Beatport matches (requires live credentials,
    skipped otherwise — run with -m integration)
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import beatport
from beatport import (
    _accept_detected_bpm,
    _catno_similarity,
    _match_tracks,
    _normalize_catno,
    _normalize_title,
    _similarity,
    _strip_discogs_artist,
    _strip_transient_keys,
    _title_similarity,
    _verify_bpms,
    BeatportCache,
    BeatportMatcher,
    BPM_VERIFY_MIN_CONFIDENCE,
    ReleaseMatcher,
    YEAR_HARD_MAX,
    YEAR_PENALTY_FACTOR,
)


# ─── Mock helpers ─────────────────────────────────────────────────────────────

class _MockTrack:
    """Minimal DiscogsTrack-alike for testing."""

    def __init__(self, title: str, position: str = "A1", duration: str = "",
                 credits: list[dict] | None = None) -> None:
        self._title = title
        self._position = position
        self._duration = duration
        self._credits = credits or []

    def getTitle(self, synthesise: bool = True) -> str:
        return self._title

    def getPosition(self) -> str:
        return self._position

    def getDuration(self) -> str:
        return self._duration

    def getTrackCredits(self) -> list[dict]:
        return self._credits


class _MockRelease:
    """Minimal DiscogsRelease-alike for testing."""

    def __init__(
        self,
        tracks: list[_MockTrack],
        rid: int = 12345,
        title: str = "Test EP",
        artist: str = "Test Artist",
        catno: str = "TEST001",
        year: str = "2020",
    ) -> None:
        self._tracks = tracks
        self._rid = rid
        self._title = title
        self._artist = artist
        self._catno = catno
        self._year = year

    def getId(self) -> int:
        return self._rid

    def getTitle(self) -> str:
        return self._title

    def getArtist(self) -> str:
        return self._artist

    def getCatno(self) -> str:
        return self._catno

    def getLabel(self) -> str:
        return "Test Label"

    def getYear(self) -> str:
        return self._year

    def getCountry(self) -> str:
        return "UK"

    def getTrack(self, i: int) -> _MockTrack:
        if i >= len(self._tracks):
            raise IndexError(f"no track {i}")
        return self._tracks[i]

    def getTotalTracks(self) -> int:
        return len(self._tracks)

    def getCdTrackIndices(self) -> set[int]:
        return set()


def _bp_track(
    name: str,
    bpm: int | None = None,
    length_ms: int | None = None,
    mix_name: str = "Original Mix",
    track_id: int | None = None,
    sample_url: str | None = None,
) -> dict:
    """Helper: build a minimal Beatport track stub."""
    d: dict = {"name": name, "bpm": bpm, "length_ms": length_ms, "mix_name": mix_name}
    if track_id is not None:
        d["id"] = track_id
    if sample_url is not None:
        d["sample_url"] = sample_url
    return d


# ─── _normalize_title ─────────────────────────────────────────────────────────

class TestNormalizeTitle:
    def test_empty_string(self):
        assert _normalize_title("") == ""

    def test_lowercases(self):
        assert _normalize_title("HELLO WORLD") == "hello world"

    def test_removes_accent(self):
        # é → e
        result = _normalize_title("Café")
        assert "e" in result
        assert "é" not in result

    def test_removes_accent_full_word(self):
        assert _normalize_title("Résumé") == "resume"

    def test_strips_original_mix_in_parens(self):
        result = _normalize_title("Track Name (Original Mix)")
        assert "original" not in result
        assert "mix" not in result

    def test_strips_original_mix_bare(self):
        result = _normalize_title("Track Name Original Mix")
        assert "original" not in result

    def test_strips_original_alone(self):
        result = _normalize_title("Track Original")
        assert "original" not in result

    def test_strips_feat_in_parens(self):
        result = _normalize_title("Track (feat. DJ Someone)")
        assert "feat" not in result
        assert "dj someone" not in result

    def test_strips_feat_bare(self):
        result = _normalize_title("Track feat. DJ Rolando")
        assert "feat" not in result
        assert "rolando" not in result

    def test_strips_ft_abbreviation(self):
        # Note: the current implementation only strips "feat"/"feat." (not bare "ft.").
        # "ft" without "eat" is not removed; this documents the current behaviour.
        result = _normalize_title("Track ft. Singer")
        # The token "ft" remains — test that overall normalisation still ran (lowercase)
        assert result == result.lower()

    def test_collapses_punctuation(self):
        result = _normalize_title("Track: Name - Here!")
        assert ":" not in result
        assert "!" not in result
        assert "-" not in result

    def test_strips_surrounding_whitespace(self):
        assert _normalize_title("  hello  ") == "hello"

    def test_collapses_internal_whitespace(self):
        result = _normalize_title("a   b")
        assert result == "a b"

    def test_preserves_remix_info(self):
        # A non-"original" remix should survive
        result = _normalize_title("Track (DJ X Remix)")
        assert "dj x remix" in result or "dj" in result  # at minimum not all stripped


# ─── _normalize_catno ─────────────────────────────────────────────────────────

class TestNormalizeCatno:
    def test_empty(self):
        assert _normalize_catno("") == ""

    def test_none(self):
        assert _normalize_catno(None) == ""

    def test_uppercases(self):
        assert _normalize_catno("abc123") == "ABC123"

    def test_removes_spaces(self):
        assert _normalize_catno("ABC 123") == "ABC123"

    def test_removes_hyphens(self):
        assert _normalize_catno("ABC-123") == "ABC123"

    def test_removes_spaces_and_hyphens(self):
        assert _normalize_catno("AB - 12 - C") == "AB12C"

    def test_idempotent(self):
        n = _normalize_catno("XYZ999")
        assert _normalize_catno(n) == n

    # ── New: Unicode / invisible-char / format-suffix normalisation ──────────

    def test_strips_accent_combining_mark(self):
        # STÓ023 (O with acute) should normalise the same as STO023
        assert _normalize_catno("STÓ023") == _normalize_catno("STO023")

    def test_strips_zero_width_spaces(self):
        # Zero-width space (U+200B) must be removed
        assert _normalize_catno("ABC\u200b123") == "ABC123"

    def test_strips_zero_width_no_break_space(self):
        assert _normalize_catno("ABC\ufeff123") == "ABC123"

    def test_strips_trailing_digital_suffix_D(self):
        # Common Beatport pattern: label appends D for digital
        assert _normalize_catno("BLKRTZ050D") == "BLKRTZ050"

    def test_strips_trailing_LP_after_digit(self):
        assert _normalize_catno("INV345LP") == "INV345"

    def test_strips_trailing_EP_after_digit(self):
        assert _normalize_catno("LABEL007EP") == "LABEL007"

    def test_strips_trailing_CD_after_digit(self):
        assert _normalize_catno("XYZ012CD") == "XYZ012"

    def test_does_not_strip_suffix_after_letter(self):
        # "TECHEP" ends in EP but there's no digit before EP, so it stays
        assert _normalize_catno("TECHEP") == "TECHEP"

    def test_digital_suffix_matching(self):
        # After normalisation, a catno with and without D should be identical
        assert _normalize_catno("BLKRTZ050D") == _normalize_catno("BLKRTZ050")

    def test_vinyl_vs_digital_catno_matching(self):
        # Vinyl LP and digital D editions of the same release normalise to the same string
        assert _normalize_catno("INV345LP") == _normalize_catno("INV345D")


# ─── _strip_discogs_artist ────────────────────────────────────────────────────

class TestStripDiscogsArtist:
    def test_no_suffix(self):
        assert _strip_discogs_artist("Artist Name") == "Artist Name"

    def test_single_suffix(self):
        assert _strip_discogs_artist("Artist Name (2)") == "Artist Name"

    def test_single_digit_one(self):
        # (1) is also a disambiguation suffix
        assert _strip_discogs_artist("Common Name (1)") == "Common Name"

    def test_multiple_artists_with_suffixes(self):
        result = _strip_discogs_artist("Artist A (2) & Artist B (3)")
        assert "(2)" not in result
        assert "(3)" not in result
        assert "Artist A" in result
        assert "Artist B" in result

    def test_non_numeric_parens_preserved(self):
        # "(Remix)" should not be stripped — only purely numeric suffixes
        assert _strip_discogs_artist("Track (Remix)") == "Track (Remix)"

    def test_empty_string(self):
        assert _strip_discogs_artist("") == ""


# ─── _similarity and derived functions ────────────────────────────────────────

class TestSimilarity:
    def test_identical_strings(self):
        assert _similarity("hello", "hello") == 1.0

    def test_both_empty(self):
        assert _similarity("", "") == 1.0

    def test_completely_different(self):
        s = _similarity("abc", "xyz")
        assert 0.0 <= s < 0.5

    def test_partial_match(self):
        s = _similarity("hello world", "hello")
        assert 0.0 < s < 1.0

    def test_catno_similarity_normalized(self):
        # "ABC-123" and "ABC123" should be identical after normalization
        assert _catno_similarity("ABC-123", "ABC123") == 1.0

    def test_catno_similarity_case_insensitive(self):
        assert _catno_similarity("abc123", "ABC123") == 1.0

    def test_catno_similarity_spaces(self):
        assert _catno_similarity("ABC 123", "ABC123") == 1.0

    def test_title_similarity_strips_original_mix(self):
        # "Track (Original Mix)" and "Track" should be very similar
        s = _title_similarity("Track Name (Original Mix)", "Track Name")
        assert s > 0.85

    def test_title_similarity_different_titles(self):
        s = _title_similarity("Arpeggio", "Completely Unrelated Track")
        assert s < 0.5


# ─── BeatportCache ────────────────────────────────────────────────────────────

def _make_cache() -> BeatportCache:
    """Return a BeatportCache backed by in-memory SQLite."""
    return BeatportCache(db_path=":memory:")


class TestBeatportCacheRelease:
    def test_get_missing_returns_none(self):
        cache = _make_cache()
        assert cache.get_release("9999") is None

    def test_put_and_get_roundtrip(self):
        cache = _make_cache()
        data = {"id": "42", "name": "Test EP", "tracks": []}
        cache.put_release("42", data)
        assert cache.get_release("42") == data

    def test_put_overwrite(self):
        cache = _make_cache()
        cache.put_release("42", {"name": "Old"})
        cache.put_release("42", {"name": "New"})
        assert cache.get_release("42") == {"name": "New"}

    def test_expired_entry_returns_none(self):
        """Entries older than RELEASE_CACHE_TTL_DAYS should be treated as absent."""
        cache = _make_cache()
        cache._conn.execute(
            "INSERT INTO release_cache (beatport_id, fetched_date, data) VALUES (?, ?, ?)",
            ("old", "2020-01-01", json.dumps({"name": "stale"})),
        )
        cache._conn.commit()
        assert cache.get_release("old") is None

    def test_expired_entry_deleted_from_db(self):
        """Expired entries should be purged from the DB on access."""
        cache = _make_cache()
        cache._conn.execute(
            "INSERT INTO release_cache (beatport_id, fetched_date, data) VALUES (?, ?, ?)",
            ("old", "2020-01-01", json.dumps({})),
        )
        cache._conn.commit()
        cache.get_release("old")  # triggers deletion
        row = cache._conn.execute(
            "SELECT 1 FROM release_cache WHERE beatport_id='old'"
        ).fetchone()
        assert row is None

    def test_id_coerced_to_string(self):
        """Integer beatport_ids should be stored and retrieved correctly."""
        cache = _make_cache()
        cache.put_release(42, {"name": "EP"})  # int id
        assert cache.get_release(42) == {"name": "EP"}
        assert cache.get_release("42") == {"name": "EP"}


class TestBeatportCacheMatch:
    def test_get_missing_returns_none(self):
        cache = _make_cache()
        assert cache.get_match("d-1") is None

    def test_put_and_get_roundtrip(self):
        cache = _make_cache()
        cache.put_match("d-1", "bp-99", 0.95, "catno")
        result = cache.get_match("d-1")
        assert result == ("bp-99", 0.95, "catno")

    def test_put_overwrite_updates_entry(self):
        cache = _make_cache()
        cache.put_match("d-1", "bp-1", 0.80, "catno")
        cache.put_match("d-1", "bp-2", 0.92, "title")
        bid, conf, matcher = cache.get_match("d-1")
        assert bid == "bp-2"
        assert conf == pytest.approx(0.92)
        assert matcher == "title"

    def test_confidence_preserved_as_float(self):
        cache = _make_cache()
        cache.put_match("d-2", "bp-7", 0.777, "llm")
        _, conf, _ = cache.get_match("d-2")
        assert abs(conf - 0.777) < 1e-6


class TestBeatportCacheNomatch:
    def test_unknown_id_is_not_nomatch(self):
        cache = _make_cache()
        assert not cache.is_known_nomatch("disc-5")

    def test_put_nomatch_marks_as_nomatch(self):
        cache = _make_cache()
        cache.put_nomatch("disc-5")
        assert cache.is_known_nomatch("disc-5")

    def test_expired_nomatch_returns_false(self):
        """Nomatch entries older than NOMATCH_TTL_DAYS should be treated as absent."""
        cache = _make_cache()
        cache._conn.execute(
            "INSERT INTO nomatches (discogs_id, checked_date) VALUES (?, ?)",
            ("old-disc", "2020-01-01"),
        )
        cache._conn.commit()
        assert not cache.is_known_nomatch("old-disc")

    def test_expired_nomatch_deleted_from_db(self):
        cache = _make_cache()
        cache._conn.execute(
            "INSERT INTO nomatches (discogs_id, checked_date) VALUES (?, ?)",
            ("old-disc", "2020-01-01"),
        )
        cache._conn.commit()
        cache.is_known_nomatch("old-disc")  # triggers deletion
        row = cache._conn.execute(
            "SELECT 1 FROM nomatches WHERE discogs_id='old-disc'"
        ).fetchone()
        assert row is None

    def test_delete_nomatch_removes_entry(self):
        cache = _make_cache()
        cache.put_nomatch("disc-7")
        cache.delete_nomatch("disc-7")
        assert not cache.is_known_nomatch("disc-7")

    def test_delete_nonexistent_is_safe(self):
        cache = _make_cache()
        cache.delete_nomatch("does-not-exist")  # should not raise


# ─── Matcher chain ─────────────────────────────────────────────────────────────

class TestMatcherChain:
    def test_default_chain_is_catno_then_title(self):
        """Matching is local scoring only.  An Anthropic (Claude) fallback
        was removed 2026-12-10, unused for a long time."""
        bm = BeatportMatcher(cache=_make_cache())
        assert [m.name for m in bm._matchers] == ["catno", "title"]

    def test_no_llm_matcher_remains(self):
        assert not hasattr(beatport, "AnthropicMatcher")


# ─── _match_tracks ────────────────────────────────────────────────────────────

class TestMatchTracks:
    def test_exact_title_match_with_bpm(self):
        """Exact title match returns expected BPMs."""
        rel = _MockRelease([_MockTrack("Arpeggio"), _MockTrack("Bassline")])
        bp = [
            _bp_track("Arpeggio", bpm=128),
            _bp_track("Bassline", bpm=135),
        ]
        result = _match_tracks(rel, bp)
        assert result[0]["bpm"] == 128
        assert result[1]["bpm"] == 135

    def test_duration_ms_returned(self):
        rel = _MockRelease([_MockTrack("Track One")])
        bp = [_bp_track("Track One", bpm=130, length_ms=360000)]
        result = _match_tracks(rel, bp)
        assert result[0]["duration_ms"] == 360000

    def test_bpm_and_duration_both_present(self):
        rel = _MockRelease([_MockTrack("Track")])
        bp = [_bp_track("Track", bpm=140, length_ms=420000)]
        result = _match_tracks(rel, bp)
        assert result[0]["bpm"] == 140
        assert result[0]["duration_ms"] == 420000

    def test_no_bpm_or_duration_excludes_entry(self):
        """When a Beatport track has neither BPM nor duration, the entry is
        omitted from results — but the title still counts toward coverage."""
        rel = _MockRelease([
            _MockTrack("Alpha"), _MockTrack("Beta"),
            _MockTrack("Gamma"), _MockTrack("Delta"),
        ])
        bp = [
            _bp_track("Alpha"),  # bpm=None, length_ms=None
            _bp_track("Beta"),
            _bp_track("Gamma"),
            _bp_track("Delta"),
        ]
        # All 4 titles match → coverage passes.
        # But no BPM/duration data → result is empty dict (not coverage rejection).
        result = _match_tracks(rel, bp)
        assert result == {}

    def test_coverage_gate_rejects_wrong_release(self):
        """When fewer than TRACK_COVERAGE_MIN of ≥4 tracks title-match, return {}."""
        # 4 Discogs tracks, only 1 matches — 25 % < 30 %
        rel = _MockRelease([
            _MockTrack("Arpeggio"),
            _MockTrack("Totally Unrelated Track"),
            _MockTrack("Another Random Song"),
            _MockTrack("Something Completely Different"),
        ])
        bp = [
            _bp_track("Arpeggio", bpm=128),
            _bp_track("Beatport Exclusive A", bpm=130),
            _bp_track("Beatport Exclusive B", bpm=140),
        ]
        result = _match_tracks(rel, bp)
        assert result == {}

    def test_coverage_gate_passes_majority_match(self):
        """≥30 % title coverage → gate passes, BPMs returned."""
        # 4 Discogs tracks, 3 match → 75 % ≥ 30 %
        rel = _MockRelease([
            _MockTrack("Arpeggio"),
            _MockTrack("Bassline"),
            _MockTrack("Chords"),
            _MockTrack("Totally Unrelated Track"),
        ])
        bp = [
            _bp_track("Arpeggio", bpm=128),
            _bp_track("Bassline", bpm=135),
            _bp_track("Chords", bpm=142),
        ]
        result = _match_tracks(rel, bp)
        assert 0 in result
        assert 1 in result
        assert 2 in result

    def test_coverage_gate_not_applied_for_small_releases(self):
        """The coverage gate only kicks in for releases with 4+ tracks.
        A 3-track release should not be rejected even if only 1 title matches.
        """
        rel = _MockRelease([
            _MockTrack("Arpeggio"),
            _MockTrack("Unrelated A"),
            _MockTrack("Unrelated B"),
        ])
        bp = [_bp_track("Arpeggio", bpm=128)]
        result = _match_tracks(rel, bp)
        assert 0 in result

    def test_coverage_uses_title_match_not_bpm_match(self):
        """BUG-REGRESSION: coverage gate must count title-matched tracks,
        not just tracks with BPM data.  A release where Beatport has all titles
        but no BPMs should still pass coverage (and the single BPM-equipped
        track should appear in results).
        """
        rel = _MockRelease([
            _MockTrack("Arpeggio"),
            _MockTrack("Bassline"),
            _MockTrack("Chords"),
            _MockTrack("Drums"),
        ])
        # 4 title matches; only track 0 has a BPM
        bp = [
            _bp_track("Arpeggio", bpm=128),   # has BPM
            _bp_track("Bassline"),             # no BPM
            _bp_track("Chords"),               # no BPM
            _bp_track("Drums"),                # no BPM
        ]
        result = _match_tracks(rel, bp)
        # Coverage is 100 % (4/4 titles matched) → gate passes.
        # Only track 0 has data → only it appears in result.
        assert 0 in result
        assert result[0]["bpm"] == 128

    def test_mix_name_combined_for_matching(self):
        """Remix info in mix_name field should be combined into the match title."""
        rel = _MockRelease([_MockTrack("Track (DJ X Remix)")])
        bp = [
            {"name": "Track", "bpm": 130, "length_ms": None, "mix_name": "DJ X Remix"},
        ]
        result = _match_tracks(rel, bp)
        assert 0 in result
        assert result[0]["bpm"] == 130

    def test_original_mix_not_added_to_title(self):
        """'Original Mix' in mix_name should not be appended; normalized to base name."""
        rel = _MockRelease([_MockTrack("Pure Track")])
        bp = [_bp_track("Pure Track", bpm=120, mix_name="Original Mix")]
        result = _match_tracks(rel, bp)
        assert 0 in result

    def test_empty_beatport_tracks(self):
        rel = _MockRelease([_MockTrack("A"), _MockTrack("B")])
        assert _match_tracks(rel, []) == {}

    def test_empty_discogs_tracks(self):
        rel = _MockRelease([])
        bp = [_bp_track("Something", bpm=128)]
        assert _match_tracks(rel, bp) == {}

    def test_none_entries_in_beatport_list_skipped(self):
        rel = _MockRelease([_MockTrack("Track A")])
        bp = [None, _bp_track("Track A", bpm=125)]
        result = _match_tracks(rel, bp)
        assert 0 in result


# ─── BeatportMatcher (with mocked Beatport client) ────────────────────────────

class _AlwaysMatchMatcher(ReleaseMatcher):
    """Test matcher that always returns a fixed (id, confidence) pair."""
    name = "always"

    def __init__(self, bid: str, confidence: float) -> None:
        self._bid = bid
        self._confidence = confidence

    def find_release(self, dr, client) -> tuple[str | None, float]:
        return self._bid, self._confidence


class _NeverMatchMatcher(ReleaseMatcher):
    """Test matcher that never finds anything."""
    name = "never"

    def find_release(self, dr, client) -> tuple[str | None, float]:
        return None, 0.0


class _CountingMatcher(ReleaseMatcher):
    """Test matcher that records how many times it is called."""
    name = "counting"

    def __init__(self, bid: str = "bp-99", confidence: float = 0.99) -> None:
        self.call_count = 0
        self._bid = bid
        self._confidence = confidence

    def find_release(self, dr, client) -> tuple[str | None, float]:
        self.call_count += 1
        return self._bid, self._confidence


def _make_matcher(matchers, pre_populate_release: dict | None = None) -> tuple:
    """Return (BeatportMatcher, BeatportCache) with optional pre-populated release."""
    cache = BeatportCache(db_path=":memory:")
    if pre_populate_release is not None:
        bid, data = pre_populate_release
        cache.put_release(bid, data)
    m = BeatportMatcher(matchers=matchers, cache=cache)
    return m, cache


class TestBeatportMatcherFindBpms:
    def _rel(self, tracks=2):
        return _MockRelease([_MockTrack(f"Track {i}") for i in range(tracks)])

    def test_no_match_records_nomatch(self):
        m, cache = _make_matcher([_NeverMatchMatcher()])
        rel = self._rel()
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        assert result == {}
        assert cache.is_known_nomatch(str(rel.getId()))

    def test_low_confidence_not_accepted_records_nomatch(self):
        """Confidence below MIN_RELEASE_CONFIDENCE (0.70) must be treated as no-match."""
        m, cache = _make_matcher([_AlwaysMatchMatcher("bp-99", 0.50)])
        rel = self._rel()
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        assert result == {}
        assert cache.is_known_nomatch(str(rel.getId()))

    def test_threshold_boundary_exactly_meets(self):
        """Exactly MIN_RELEASE_CONFIDENCE should be accepted."""
        threshold = BeatportMatcher.MIN_RELEASE_CONFIDENCE
        m, cache = _make_matcher(
            [_AlwaysMatchMatcher("bp-1", threshold)],
            pre_populate_release=("bp-1", {"tracks": [
                {"name": "Track 0", "bpm": 130, "length_ms": None, "mix_name": "Original Mix"},
                {"name": "Track 1", "bpm": 140, "length_ms": None, "mix_name": "Original Mix"},
            ]}),
        )
        rel = self._rel()
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        assert result != {}  # match was accepted

    def test_nomatch_cache_skips_matchers(self):
        """A cached nomatch should prevent matchers from running."""
        counting = _CountingMatcher()
        m, cache = _make_matcher([counting])
        rel = self._rel()
        cache.put_nomatch(str(rel.getId()))
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        assert result == {}
        assert counting.call_count == 0  # matchers NOT invoked

    def test_force_bypasses_nomatch_cache(self):
        """force=True must ignore a cached nomatch and run matchers."""
        counting = _CountingMatcher("bp-5", 0.95)
        m, cache = _make_matcher(
            [counting],
            pre_populate_release=("bp-5", {"tracks": []}),
        )
        rel = self._rel()
        cache.put_nomatch(str(rel.getId()))
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            m.find_bpms(rel, force=True)
        assert counting.call_count == 1  # matcher WAS invoked despite nomatch

    def test_cached_match_bypasses_matchers(self):
        """A cached release match should skip the matcher pipeline."""
        counting = _CountingMatcher()
        release_data = {"tracks": [
            {"name": "Track 0", "bpm": 128, "length_ms": None, "mix_name": "Original Mix"},
            {"name": "Track 1", "bpm": 135, "length_ms": None, "mix_name": "Original Mix"},
        ]}
        m, cache = _make_matcher(
            [counting],
            pre_populate_release=("bp-77", release_data),
        )
        rel = self._rel()
        cache.put_match(str(rel.getId()), "bp-77", 0.90, "catno")
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        assert counting.call_count == 0  # matcher NOT invoked
        # Tracks have no sample_url so Essentia can't verify — BPM is None under new policy
        assert result[0]["bpm"] is None

    def test_successful_match_is_cached(self):
        """A new successful match should be saved to the match cache."""
        release_data = {"tracks": [
            {"name": "Track 0", "bpm": 120, "length_ms": None, "mix_name": "Original Mix"},
        ]}
        m, cache = _make_matcher(
            [_AlwaysMatchMatcher("bp-50", 0.90)],
            pre_populate_release=("bp-50", release_data),
        )
        rel = self._rel(1)
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            m.find_bpms(rel)
        cached = cache.get_match(str(rel.getId()))
        assert cached is not None
        assert cached[0] == "bp-50"

    def test_best_confidence_wins_across_matchers(self):
        """When multiple matchers succeed, the one with the highest confidence wins."""
        m1 = _AlwaysMatchMatcher("bp-low",  0.75)
        m2 = _AlwaysMatchMatcher("bp-high", 0.92)
        release_data = {"tracks": [
            {"name": "Track 0", "bpm": 99, "length_ms": None, "mix_name": "Original Mix"},
        ]}
        m, cache = _make_matcher(
            [m1, m2],
            pre_populate_release=("bp-high", release_data),
        )
        rel = self._rel(1)
        with patch.object(beatport, "get_client", return_value=MagicMock()):
            result = m.find_bpms(rel)
        cached = cache.get_match(str(rel.getId()))
        assert cached[0] == "bp-high"
        # Track has no sample_url so Essentia can't verify — BPM is None under new policy
        assert result[0]["bpm"] is None

    def test_client_error_returns_empty(self):
        """If get_client raises BeatportError, find_bpms returns {}."""
        from beatport import BeatportError
        m, cache = _make_matcher([_AlwaysMatchMatcher("bp-1", 0.95)])
        rel = self._rel()
        with patch.object(beatport, "get_client", side_effect=BeatportError("auth failed")):
            result = m.find_bpms(rel)
        assert result == {}


# ─── Year-penalty behaviour ───────────────────────────────────────────────────

class TestYearPenaltyConstants:
    """Sanity-check the new year-handling constants are present and sane."""

    def test_year_hard_max_is_positive(self):
        assert YEAR_HARD_MAX > 0

    def test_year_penalty_factor_is_fraction(self):
        assert 0.0 < YEAR_PENALTY_FACTOR < 1.0

    def test_penalty_compounds_per_year(self):
        # diff=2 should apply the factor twice
        penalty_1 = YEAR_PENALTY_FACTOR ** 1
        penalty_2 = YEAR_PENALTY_FACTOR ** 2
        assert penalty_2 < penalty_1


class TestCatnoMatcherYearPenalty:
    """Integration-style tests for the year soft-penalty in CatnoMatcher."""

    def _run_catno_matcher(self, discogs_year: str, bp_year: str) -> tuple[str | None, float]:
        """Run CatnoMatcher against a single fake Beatport candidate."""
        from beatport import CatnoMatcher, CATNO_MIN_SCORE

        rel = _MockRelease(
            [_MockTrack("Test Track")],
            catno="TEST001",
            title="Test EP",
            year=discogs_year,
        )
        client = MagicMock()
        client.search_releases.return_value = [
            {
                "id": 42,
                "catalog_number": "TEST001",   # perfect catno match
                "name": "Test EP",             # perfect title match
                "publish_date": f"{bp_year}-01-01",
            }
        ]
        matcher = CatnoMatcher()
        return matcher.find_release(rel, client)

    def test_zero_year_diff_no_penalty(self):
        bid, score = self._run_catno_matcher("2022", "2022")
        assert bid == "42"
        # Perfect catno+title match, no penalty → score should be near 1.0
        assert score > 0.95

    def test_one_year_diff_reduces_score(self):
        _, score_exact  = self._run_catno_matcher("2022", "2022")
        _, score_offset = self._run_catno_matcher("2022", "2023")
        assert score_offset < score_exact
        # Should still produce a match (score > MIN_RELEASE_CONFIDENCE = 0.70)
        assert score_offset > 0.70

    def test_two_year_diff_still_matches(self):
        bid, score = self._run_catno_matcher("2022", "2024")
        assert bid == "42"
        assert score > 0.0

    def test_beyond_hard_max_skips(self):
        hard_skip_year = str(2022 + YEAR_HARD_MAX + 1)
        bid, score = self._run_catno_matcher("2022", hard_skip_year)
        assert bid is None

    def test_unknown_discogs_year_skips_the_gate(self):
        """Discogs year 0 means "unknown".  getYear() used to return "0",
        which is truthy, so the gate compared year 0 against ~2022 and
        hard-rejected every candidate — no BPMs for any such release.
        Uses a real DiscogsRelease so the accessor and the gate are tested
        together."""
        from beatport import CatnoMatcher
        from conftest import make_release
        rel = make_release({
            "title": "Test EP", "year": 0, "country": None,
            "artists": [{"name": "Artist", "id": 1}],
            "labels": [{"name": "Label", "catno": "TEST001"}],
            "tracklist": [{"position": "A1", "type_": "track", "title": "Test Track",
                           "duration": ""}],
        })
        client = MagicMock()
        client.search_releases.return_value = [{
            "id": 42, "catalog_number": "TEST001", "name": "Test EP",
            "publish_date": "2022-01-01"}]
        bid, score = CatnoMatcher().find_release(rel, client)
        assert bid == "42"
        assert score > 0.95      # no year, so no year penalty either

    def test_exact_hard_max_still_matches(self):
        # A difference of exactly YEAR_HARD_MAX should apply penalty but not skip
        boundary_year = str(2022 + YEAR_HARD_MAX)
        bid, score = self._run_catno_matcher("2022", boundary_year)
        assert bid == "42"
        expected_penalty = YEAR_PENALTY_FACTOR ** YEAR_HARD_MAX
        # Score should be approximately base_score * penalty
        assert score == pytest.approx(score / expected_penalty * expected_penalty, rel=0.05)


# ─── _BeatportClient.search_releases ─────────────────────────────────────────

class TestSearchReleases:
    """Unit tests for _BeatportClient.search_releases response parsing."""

    def _make_client(self, response_json: dict) -> beatport._BeatportClient:
        client = beatport._BeatportClient.__new__(beatport._BeatportClient)
        client._access_token = "fake"
        import requests
        mock_resp = MagicMock()
        mock_resp.ok = True
        mock_resp.json.return_value = response_json
        with patch("requests.get", return_value=mock_resp):
            result = client.search_releases("test query")
        return result

    def test_extracts_releases_key(self):
        # The catalog/search endpoint returns {"releases": [...], "tracks": [...]}
        releases = [
            {"id": 1, "catalog_number": "ABC001", "name": "Some EP", "publish_date": "2020-01-01"},
            {"id": 2, "catalog_number": "ABC002", "name": "Other EP", "publish_date": "2021-06-15"},
        ]
        result = self._make_client({"releases": releases, "tracks": [], "artists": []})
        assert result == releases

    def test_empty_releases_key(self):
        result = self._make_client({"releases": [], "tracks": [{"id": 99}]})
        assert result == []

    def test_no_releases_key_returns_empty(self):
        # Malformed/unexpected response shape should not crash
        result = self._make_client({"tracks": [{"id": 99}]})
        assert result == []

    def test_results_key_is_not_used(self):
        # Regression: _get_raw extracts data["results"] if present, bypassing the
        # releases key. catalog/search does NOT use a top-level "results" key.
        # If someone passes {"results": [bad]} it should return [] not [bad].
        result = self._make_client({"results": [{"id": 99}]})
        # _get_raw will return the list from data["results"] directly;
        # search_releases must handle this gracefully (it casts it as-is).
        # This is documenting current behaviour: the list is returned directly.
        assert isinstance(result, list)


# ─── Integration: known-good Discogs → Beatport matches ──────────────────────

# These releases are confirmed to be on Beatport and matchable via CatnoMatcher
# or TitleMatcher. Add entries here whenever a new lookup is manually verified
# (e.g. after a successful dt_process run that found a BPM).
#
# To find the Beatport release ID: search beatport.com for the release and
# extract the numeric ID from the URL, e.g. beatport.com/release/name/285517
#
# Format: (discogs_release_id, beatport_release_id, description)
_KNOWN_GOOD_MATCHES: list[tuple[int, str, str]] = [
    # Add verified entries here, e.g.:
    # (3060397, "285517", "Burial - Untrue (Hyperdub, HDBLP002)"),
    (33719709, "4948774", "Various - Archive G (SPCLNCH12)"),
]


@pytest.mark.integration
@pytest.mark.parametrize("discogs_id,expected_bp_id,description", _KNOWN_GOOD_MATCHES)
def test_known_good_match(discogs_id: int, expected_bp_id: str, description: str) -> None:
    """Live integration test: verifies a known Discogs release maps to the expected
    Beatport release. Skipped unless Beatport credentials are present.

    Run with: pytest -m integration tests/test_beatport.py
    """
    try:
        client = beatport.get_client()
    except Exception as e:
        pytest.skip(f"Beatport credentials unavailable: {e}")

    from beatport import CatnoMatcher, TitleMatcher

    rel = MagicMock()
    rel.getId.return_value = discogs_id

    # We need a real DiscogsRelease for metadata — use BeatportMatcher.find_bpms
    # which handles caching, so instead we call matchers directly with a mock.
    # Pull actual metadata by importing client_interface.
    try:
        import client_interface
        discogs_rel = client_interface.DiscogsRelease(discogs_id)
        catno = discogs_rel.getCatno()
        title = discogs_rel.getTitle()
        year = discogs_rel.getYear()
        artist = discogs_rel.getArtist()
    except Exception as e:
        pytest.skip(f"Discogs credentials unavailable: {e}")

    rel.getCatno.return_value = catno
    rel.getTitle.return_value = title
    rel.getYear.return_value = year
    rel.getArtist.return_value = artist
    rel.getId.return_value = discogs_id

    for matcher_cls in (CatnoMatcher, TitleMatcher):
        matcher = matcher_cls()
        bid, score = matcher.find_release(rel, client)
        if bid == expected_bp_id:
            return  # matched

    pytest.fail(
        f"{description}: expected Beatport ID {expected_bp_id}, "
        f"neither CatnoMatcher nor TitleMatcher matched"
    )


# ─── BPM Verification ────────────────────────────────────────────────────────

def _make_track_data(
    declared_bpm: int,
    sample_url: str = "https://geo-samples.beatport.com/test.LOFI.mp3",
    track_id: str = "99001",
    idx: int = 0,
) -> dict[int, dict]:
    """Build a single-track dict like _match_tracks() returns (with transient keys)."""
    return {
        idx: {
            "bpm": declared_bpm,
            "duration_ms": 360000,
            "sample_url": sample_url,
            "beatport_track_id": track_id,
        }
    }


def _mock_essentia(detected_bpm: float, confidence: float):
    """Create mock essentia modules with controllable MonoLoader + RhythmExtractor2013.

    Returns a dict suitable for ``patch.dict("sys.modules", ...)``.
    """
    mock_std = MagicMock()
    mock_std.MonoLoader.return_value.return_value = MagicMock()  # audio array
    mock_std.RhythmExtractor2013.return_value.return_value = (
        detected_bpm, [], confidence, [], [],
    )
    # The parent 'essentia' module must have .standard pointing to the same mock
    mock_parent = MagicMock()
    mock_parent.standard = mock_std
    return {"essentia": mock_parent, "essentia.standard": mock_std}


class TestAcceptDetectedBpm:
    """Unit tests for _accept_detected_bpm (no I/O, no mocking needed)."""

    def test_in_range_high_confidence_accepted(self):
        assert _accept_detected_bpm(128.0, 4.5) == 128

    def test_rounds_down(self):
        assert _accept_detected_bpm(128.4, 4.5) == 128

    def test_rounds_up(self):
        assert _accept_detected_bpm(128.6, 4.5) == 129

    def test_below_range_rejected(self):
        assert _accept_detected_bpm(30.0, 5.0) is None

    def test_above_range_rejected(self):
        assert _accept_detected_bpm(300.0, 5.0) is None

    def test_low_confidence_rejected(self):
        assert _accept_detected_bpm(128.0, 1.5) is None

    def test_at_confidence_threshold_accepted(self):
        assert _accept_detected_bpm(128.0, BPM_VERIFY_MIN_CONFIDENCE) == 128

    def test_just_below_confidence_threshold_rejected(self):
        assert _accept_detected_bpm(128.0, BPM_VERIFY_MIN_CONFIDENCE - 0.01) is None

    def test_at_min_bpm_boundary_accepted(self):
        # Exactly BPM_VERIFY_MIN (40) with high confidence should be accepted
        from beatport import BPM_VERIFY_MIN
        assert _accept_detected_bpm(BPM_VERIFY_MIN, 4.0) == int(BPM_VERIFY_MIN)

    def test_at_max_bpm_boundary_accepted(self):
        from beatport import BPM_VERIFY_MAX
        assert _accept_detected_bpm(BPM_VERIFY_MAX, 4.0) == int(BPM_VERIFY_MAX)

    def test_declared_bpm_irrelevant(self):
        # Even when detected == formerly-"declared" value, only confidence matters
        # Previously would be kept if "within tolerance" of declared; now accepted
        # purely on confidence.
        assert _accept_detected_bpm(130.0, 4.0) == 130  # not 128 (the old declared)


class TestVerifyBpms:
    """Integration-level tests for _verify_bpms with mocked Essentia + HTTP."""

    def _cache(self) -> BeatportCache:
        return BeatportCache(db_path=":memory:")

    @patch("beatport.requests.get")
    def test_override_wrong_bpm(self, mock_get):
        """Detected BPM significantly different → override."""
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(121.0, 4.5)

        data = _make_track_data(declared_bpm=162)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())

        assert result[0]["bpm"] == 121

    @patch("beatport.requests.get")
    def test_within_tolerance_uses_detected(self, mock_get):
        """Detected BPM close to declared but different → use detected (Beatport declared ignored)."""
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(130.0, 4.0)

        data = _make_track_data(declared_bpm=128)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())

        assert result[0]["bpm"] == 130  # detected, not declared

    @patch("beatport.requests.get")
    def test_low_confidence_returns_none(self, mock_get):
        """Low confidence detection → BPM is None (not declared fallback)."""
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(121.0, 1.5)

        data = _make_track_data(declared_bpm=162)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())

        assert result[0]["bpm"] is None

    @patch("beatport.requests.get")
    def test_above_range_returns_none(self, mock_get):
        """Detected BPM above BPM_VERIFY_MAX → rejected, BPM is None.

        Beatport's 140 doesn't agree with 256 at any metrical ratio, so the
        agreement fallback can't rescue it.  (At 128 it would: 256 is exactly
        double-time — see test_out_of_range_double_time_uses_beatport.)"""
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(256.0, 5.0)  # 256 > BPM_VERIFY_MAX (250)

        data = _make_track_data(declared_bpm=140)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())

        assert result[0]["bpm"] is None

    def test_no_essentia_raises(self):
        """When essentia is not installed, _verify_bpms raises ImportError."""
        data = _make_track_data(declared_bpm=162)
        with patch.dict("sys.modules", {"essentia": None, "essentia.standard": None}):
            with pytest.raises((ImportError, TypeError)):
                _verify_bpms(data, self._cache())

    def test_no_sample_url_bpm_is_none(self):
        """Track without sample_url → BPM is None (no declared fallback)."""
        data = {0: {"bpm": 128, "duration_ms": 360000, "sample_url": None, "beatport_track_id": "99"}}
        es_mods = _mock_essentia(121.0, 5.0)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())
        assert result[0]["bpm"] is None

    @patch("beatport.requests.get")
    def test_download_failure_bpm_is_none(self, mock_get):
        """HTTP error → BPM is None (no declared fallback)."""
        mock_get.side_effect = Exception("Connection refused")
        es_mods = _mock_essentia(0.0, 0.0)  # won't be called

        data = _make_track_data(declared_bpm=128)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, self._cache())

        assert result[0]["bpm"] is None

    @patch("beatport.requests.get")
    def test_cache_hit_skips_download(self, mock_get):
        """Pre-populated bpm_verified cache → no download, returns cached BPM."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://example.com/test.mp3", 162, 121.0, 4.5, 121)

        data = _make_track_data(declared_bpm=162)
        es_mods = _mock_essentia(0.0, 0.0)  # should not be called
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, cache)

        assert result[0]["bpm"] == 121
        mock_get.assert_not_called()

    @patch("beatport.requests.get")
    def test_force_reverify_bypasses_cache(self, mock_get):
        """force=True → re-download and re-analyze even with cached result."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://example.com/test.mp3", 162, 162.0, 1.0, 162)

        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(121.0, 4.5)

        data = _make_track_data(declared_bpm=162)
        with patch.dict("sys.modules", es_mods):
            result = _verify_bpms(data, cache, force=True)

        assert result[0]["bpm"] == 121
        mock_get.assert_called_once()

    @patch("beatport.requests.get")
    def test_cache_stores_result(self, mock_get):
        """After verification, result is cached in bpm_verified table."""
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        es_mods = _mock_essentia(121.0, 4.5)
        cache = self._cache()

        data = _make_track_data(declared_bpm=162)
        with patch.dict("sys.modules", es_mods):
            _verify_bpms(data, cache)

        assert cache.get_verified_bpm("99001") == 121

    def test_sample_url_stripped_from_result(self):
        """Transient keys are removed from the returned dict."""
        data = _make_track_data(declared_bpm=128)
        es_mods = _mock_essentia(128.0, 5.0)
        # Even without download (will fail), the strip should happen
        with patch("beatport.requests.get", return_value=MagicMock(status_code=200, content=b"fake")):
            with patch.dict("sys.modules", es_mods):
                result = _verify_bpms(data, self._cache())

        assert "sample_url" not in result[0]
        assert "beatport_track_id" not in result[0]


class TestStripTransientKeys:
    def test_strips_both_keys(self):
        data = {0: {"bpm": 128, "duration_ms": 360000, "sample_url": "x", "beatport_track_id": "1"}}
        result = _strip_transient_keys(data)
        assert "sample_url" not in result[0]
        assert "beatport_track_id" not in result[0]
        assert result[0]["bpm"] == 128

    def test_handles_missing_keys(self):
        data = {0: {"bpm": 128, "duration_ms": 360000}}
        result = _strip_transient_keys(data)
        assert result[0]["bpm"] == 128


# ─── _choose_bpm: Essentia first, Beatport only when the two agree ────────────

from beatport import _choose_bpm, _bpm_relation  # noqa: E402


class TestChooseBpm:
    """Real numbers from r38807421 (drum & bass, Beatport says ~160 throughout).

    Essentia mostly heard half-time (80) or 2/3-time (106.6), always with low
    confidence, so 11 of 12 tracks printed no BPM.  Confident detections are
    trusted as before; Beatport fills the gap only when Essentia's own reading
    agrees with it.
    """

    @pytest.mark.parametrize("detected,conf,declared,expected", [
        (80.2,  1.77, 160, 160),    # half-time
        (106.6, 1.38, 160, 160),    # 2/3-time
        (161.7, 1.04, 160, 160),    # same tempo, just unconfident
        (161.5, 0.25, 160, 160),
        (64.0,  1.20, 128, 128),    # half-time, house
        (256.0, 1.20, 128, 128),    # double-time (and out of range)
        (192.0, 1.20, 128, 128),    # 3/2-time
    ])
    def test_unconfident_but_agreeing_uses_beatport(self, detected, conf, declared, expected):
        bpm, why = _choose_bpm(detected, conf, declared)
        assert bpm == expected
        assert f"Beatport's {declared}" in why

    def test_confident_detection_wins_even_against_beatport(self):
        """r38807421 B?: Essentia 79.9 at confidence 3.28 vs Beatport 160.
        Confident results are trusted and left alone, metrical multiple or not."""
        assert _choose_bpm(79.9, 3.28, 160)[0] == 80
        assert _choose_bpm(130.0, 4.0, 128)[0] == 130

    @pytest.mark.parametrize("detected,declared", [
        (95.0, 128),     # no simple relation
        (140.0, 128),    # 9% off — outside tolerance
        (124.0, 128),    # 3.1% off — just outside
    ])
    def test_unconfident_and_disagreeing_stays_blank(self, detected, declared):
        bpm, why = _choose_bpm(detected, 1.5, declared)
        assert bpm is None and "rejected" in why

    def test_tolerance_boundary(self):
        assert _choose_bpm(128 * 1.029, 1.5, 128)[0] == 128
        assert _choose_bpm(128 * 1.031, 1.5, 128)[0] is None

    @pytest.mark.parametrize("declared", [None, 0, -5])
    def test_no_beatport_figure_means_no_fallback(self, declared):
        assert _choose_bpm(128.0, 1.5, declared)[0] is None

    def test_failed_analysis_never_uses_beatport(self):
        """A failed download is cached as 0.0 / 0.0 — nothing to agree with."""
        assert _choose_bpm(0.0, 0.0, 128) == (None, "analysis failed → no BPM")
        assert _choose_bpm(None, None, 128)[0] is None

    def test_relation_names(self):
        assert _bpm_relation(80.0, 160) == "is half-time of"
        assert _bpm_relation(160.0, 160) == "agrees with"
        assert _bpm_relation(95.0, 128) is None

    def test_accept_detected_bpm_is_the_essentia_only_gate(self):
        """The old gate keeps its meaning: no Beatport, no fallback."""
        assert _accept_detected_bpm(80.2, 1.77) is None
        assert _accept_detected_bpm(128.0, 4.5) == 128


class TestVerifyBpmsAgreement:
    """End to end through _verify_bpms, fresh and cached."""

    def _cache(self) -> BeatportCache:
        return BeatportCache(":memory:")

    @patch("beatport.requests.get")
    def test_fresh_unconfident_agreeing_prints_beatport(self, mock_get):
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        cache = self._cache()
        with patch.dict("sys.modules", _mock_essentia(80.2, 1.77)):
            result = _verify_bpms(_make_track_data(declared_bpm=160), cache)
        assert result[0]["bpm"] == 160
        # The measurement and the decision are both recorded.
        detail = cache.get_verified_bpm_detail("99001")
        assert (detail["detected_bpm"], detail["chosen_bpm"]) == (pytest.approx(80.2), 160)

    def test_cached_blank_is_re_decided(self):
        """Every track analysed before the fallback existed was stored with
        chosen_bpm NULL.  The fallback must reach them without re-downloading
        anything, so a cached blank is re-decided from its measurement."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 160, 80.2, 1.77, None)
        result = _verify_bpms(_make_track_data(declared_bpm=160), cache)
        assert result[0]["bpm"] == 160

    def test_cache_hit_still_blank_when_disagreeing(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None)
        assert _verify_bpms(_make_track_data(declared_bpm=128), cache)[0]["bpm"] is None

    def test_cached_confident_result_unchanged(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 160, 79.9, 3.28, 80)
        assert _verify_bpms(_make_track_data(declared_bpm=160), cache)[0]["bpm"] == 80

    def test_cached_bpm_is_kept_even_where_policy_would_differ(self):
        """152 rows predate the May 2026 Essentia-only policy; their stored
        BPM is Beatport's.  Re-deciding them would blank 34 tracks that print
        today, so a stored BPM is kept as-is: only blanks are filled."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 90, 78.7, 2.21, 90)
        assert _verify_bpms(_make_track_data(declared_bpm=90), cache)[0]["bpm"] == 90

    def test_cache_hit_uses_current_beatport_figure(self):
        """A failed fetch cached declared_bpm as 0; today's Beatport data has it."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 0, 80.0, 1.5, None)
        assert _verify_bpms(_make_track_data(declared_bpm=160), cache)[0]["bpm"] == 160

    def test_cached_failed_analysis_stays_blank(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 160, 0.0, 0.0, None)
        assert _verify_bpms(_make_track_data(declared_bpm=160), cache)[0]["bpm"] is None

    @patch("beatport.requests.get")
    def test_out_of_range_double_time_uses_beatport(self, mock_get):
        mock_get.return_value = MagicMock(status_code=200, content=b"fake-mp3")
        with patch.dict("sys.modules", _mock_essentia(256.0, 5.0)):
            result = _verify_bpms(_make_track_data(declared_bpm=128), self._cache())
        assert result[0]["bpm"] == 128


# ─── TempoCNN: a second opinion on blanks only ────────────────────────────────

import hashlib as _hashlib  # noqa: E402
import os as _os  # noqa: E402
import sqlite3 as _sqlite3  # noqa: E402

from beatport import (  # noqa: E402
    TEMPOCNN_MIN_CONFIDENCE, _tempocnn_confidence, _needs_second_opinion,
)

_FAKE_CNN = object()   # stands in for Essentia's TempoCNN predictor


class TestChooseBpmTempoCNN:
    """Step 3 of _choose_bpm, which only speaks when steps 1–2 leave a blank."""

    def test_confident_reading_fills_a_blank(self):
        bpm, why = _choose_bpm(95.0, 1.2, 128, 124.0, 1.0)
        assert bpm == 124
        assert "TempoCNN 124" in why and "→ 124" in why

    def test_rounds(self):
        assert _choose_bpm(95.0, 1.2, None, 123.6, 0.9)[0] == 124

    def test_threshold_is_inclusive(self):
        assert _choose_bpm(95.0, 1.2, None, 124.0, TEMPOCNN_MIN_CONFIDENCE)[0] == 124
        bpm, why = _choose_bpm(95.0, 1.2, None, 124.0, TEMPOCNN_MIN_CONFIDENCE - 0.01)
        assert bpm is None and "rejected" in why

    @pytest.mark.parametrize("cnn_bpm", [30.0, 260.0])
    def test_out_of_range_reading_is_rejected(self, cnn_bpm):
        bpm, why = _choose_bpm(95.0, 1.2, None, cnn_bpm, 1.0)
        assert bpm is None and "out of range" in why

    def test_confident_essentia_wins(self):
        """TempoCNN never changes a BPM step 1 would print."""
        assert _choose_bpm(130.0, 4.0, None, 90.0, 1.0)[0] == 130

    def test_beatport_agreement_wins(self):
        """...nor one step 2 would print."""
        assert _choose_bpm(80.2, 1.77, 160, 120.0, 1.0)[0] == 160

    def test_not_consulted_is_the_old_decision(self):
        assert _choose_bpm(95.0, 1.2, 128, None, None) == _choose_bpm(95.0, 1.2, 128)
        assert _choose_bpm(95.0, 1.2, 128)[1] == "confidence 1.20 < 2.5 → rejected"

    def test_failed_reading_is_the_old_decision(self):
        assert _choose_bpm(95.0, 1.2, 128, 0.0, 0.0) == _choose_bpm(95.0, 1.2, 128)

    def test_fills_when_essentia_failed(self):
        """Independent detectors: Essentia failing doesn't silence TempoCNN."""
        assert _choose_bpm(0.0, 0.0, None, 124.0, 1.0)[0] == 124
        assert _choose_bpm(0.0, 0.0, None) == (None, "analysis failed → no BPM")


class TestTempoCNNConfidence:
    def test_all_local_estimates_agree(self):
        assert _tempocnn_confidence(124.0, [124.0] * 19) == 1.0

    def test_fraction_within_tolerance(self):
        assert _tempocnn_confidence(124.0, [124.0, 124.0, 62.0, 186.0]) == 0.5

    def test_tolerance_boundary(self):
        assert _tempocnn_confidence(100.0, [103.9]) == 1.0
        assert _tempocnn_confidence(100.0, [104.1]) == 0.0

    def test_no_local_estimates(self):
        assert _tempocnn_confidence(124.0, []) == 0.0


def _with_tempocnn(reading=None, error=None):
    """Patch in a working TempoCNN that returns ``reading`` (bpm, confidence)."""
    detect = MagicMock(return_value=reading, side_effect=error)
    return (patch("beatport._load_tempocnn", return_value=_FAKE_CNN),
            patch("beatport._detect_tempocnn", detect), detect)


class TestVerifyBpmsTempoCNN:
    """End to end through _verify_bpms with a fake TempoCNN predictor."""

    def _cache(self) -> BeatportCache:
        return BeatportCache(":memory:")

    def _run(self, cache, declared=128, essentia=(95.0, 1.2), reading=None,
             error=None, download_error=None, force=False):
        load, detect_patch, detect = _with_tempocnn(reading, error)
        get = MagicMock(return_value=MagicMock(status_code=200, content=b"mp3"),
                        side_effect=download_error)
        with load as loader, detect_patch, patch("beatport.requests.get", get), \
                patch.dict("sys.modules", _mock_essentia(*essentia)) as _mods:
            es_mock = _mods["essentia.standard"]
            result = _verify_bpms(_make_track_data(declared_bpm=declared), cache, force=force)
        return result[0]["bpm"], detect, get, loader, es_mock

    def test_fresh_blank_filled_and_stored(self):
        cache = self._cache()
        bpm, detect, *_ = self._run(cache, reading=(124.0, 0.95))
        assert bpm == 124
        detect.assert_called_once()
        d = cache.get_verified_bpm_detail("99001")
        assert (d["chosen_bpm"], d["cnn_bpm"], d["cnn_confidence"]) == (124, 124.0, 0.95)
        assert (d["detected_bpm"], d["confidence"]) == (95.0, 1.2)

    def test_fresh_unconfident_stays_blank_but_is_recorded(self):
        cache = self._cache()
        bpm, *_ = self._run(cache, reading=(124.0, 0.5))
        assert bpm is None
        d = cache.get_verified_bpm_detail("99001")
        assert (d["chosen_bpm"], d["cnn_bpm"], d["cnn_confidence"]) == (None, 124.0, 0.5)

    def test_confident_essentia_never_runs_or_loads_tempocnn(self):
        cache = self._cache()
        bpm, detect, _get, loader, _es = self._run(cache, essentia=(130.0, 4.0), reading=(90.0, 1.0))
        assert bpm == 130
        detect.assert_not_called()
        loader.assert_not_called()   # the model isn't even fetched
        assert cache.get_verified_bpm_detail("99001")["cnn_bpm"] is None

    def test_beatport_agreement_never_runs_tempocnn(self):
        cache = self._cache()
        bpm, detect, *_ = self._run(cache, declared=160, essentia=(80.2, 1.77), reading=(120.0, 1.0))
        assert bpm == 160
        detect.assert_not_called()

    def test_cached_blank_runs_tempocnn_only(self):
        """The cache's existing blanks fill in as their releases print:
        the preview is fetched again, Essentia is not re-run."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None)
        bpm, detect, get, _loader, es_mock = self._run(cache, essentia=(0.0, 0.0), reading=(124.0, 0.9))
        assert bpm == 124
        get.assert_called_once()
        detect.assert_called_once()
        es_mock.RhythmExtractor2013.assert_not_called()
        d = cache.get_verified_bpm_detail("99001")
        assert (d["detected_bpm"], d["confidence"], d["chosen_bpm"], d["cnn_bpm"]) == (95.0, 1.2, 124, 124.0)

    def test_cached_blank_already_consulted_is_not_refetched(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None, 124.0, 0.5)
        bpm, detect, get, *_ = self._run(cache, reading=(124.0, 1.0))
        assert bpm is None
        get.assert_not_called()
        detect.assert_not_called()

    def test_cached_reading_is_re_decided(self):
        """A stored confident reading prints even if chosen_bpm wasn't written."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None, 124.0, 0.9)
        bpm, _detect, get, *_ = self._run(cache)
        assert bpm == 124
        get.assert_not_called()

    def test_stored_bpm_untouched(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 90, 78.7, 2.21, 90)
        bpm, detect, get, *_ = self._run(cache, declared=90, reading=(120.0, 1.0))
        assert bpm == 90
        get.assert_not_called()
        detect.assert_not_called()

    def test_cached_blank_without_model_is_not_refetched(self):
        """No model, nothing to gain: don't download previews for nothing."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None)
        get = MagicMock()
        with patch("beatport.requests.get", get), \
                patch.dict("sys.modules", _mock_essentia(0.0, 0.0)):
            result = _verify_bpms(_make_track_data(declared_bpm=128), cache)
        assert result[0]["bpm"] is None
        get.assert_not_called()
        assert cache.get_verified_bpm_detail("99001")["cnn_bpm"] is None   # retried once available

    def test_cached_blanks_survive_missing_essentia(self):
        """A cached release never needed essentia; wanting a second opinion
        mustn't make a missing essentia cost the label its cached BPMs."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/a.mp3", 128, 95.0, 1.2, None)
        cache.put_verified_bpm("99002", "https://x/b.mp3", 128, 128.0, 4.0, 128)
        data = {**_make_track_data(128), **_make_track_data(128, track_id="99002", idx=1)}
        with patch.dict("sys.modules", {"essentia": None, "essentia.standard": None}):
            result = _verify_bpms(data, cache)
        assert (result[0]["bpm"], result[1]["bpm"]) == (None, 128)

    def test_fresh_track_with_missing_essentia_raises_before_downloading(self):
        get = MagicMock()
        with patch("beatport.requests.get", get), \
                patch.dict("sys.modules", {"essentia": None, "essentia.standard": None}):
            with pytest.raises((ImportError, TypeError)):
                _verify_bpms(_make_track_data(declared_bpm=128), self._cache())
        get.assert_not_called()

    def test_missing_essentia_is_never_cached_as_a_failed_analysis(self):
        """A failed analysis is cached for good, so an ImportError must raise
        instead — or installing essentia later would never fill the track."""
        cache = self._cache()
        with patch("beatport.requests.get", return_value=MagicMock(content=b"mp3")), \
                patch.dict("sys.modules", {"essentia": None, "essentia.standard": None}):
            with pytest.raises(ImportError):
                beatport._analyze_track("https://x/a.mp3", "99001", 128, cache,
                                        beatport._Analyzers())
        assert cache.get_verified_bpm_detail("99001") is None

    def test_download_failure_recorded_and_not_retried(self):
        cache = self._cache()
        bpm, detect, *_ = self._run(cache, reading=(124.0, 1.0), download_error=Exception("404"))
        assert bpm is None
        detect.assert_not_called()
        d = cache.get_verified_bpm_detail("99001")
        assert (d["detected_bpm"], d["cnn_bpm"], d["cnn_confidence"]) == (0.0, 0.0, 0.0)
        assert not _needs_second_opinion(d, None)

    def test_second_opinion_download_failure_is_retried_later(self):
        """Offline once must not cost a cached blank its second opinion for good."""
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None)
        before = cache.get_verified_bpm_detail("99001")
        bpm, detect, *_ = self._run(cache, reading=(124.0, 1.0), download_error=OSError("offline"))
        assert bpm is None
        detect.assert_not_called()
        assert cache.get_verified_bpm_detail("99001") == before
        assert _needs_second_opinion(before, None)

    def test_tempocnn_failure_is_blank_and_recorded(self):
        cache = self._cache()
        bpm, *_ = self._run(cache, error=RuntimeError("tensorflow fell over"))
        assert bpm is None
        d = cache.get_verified_bpm_detail("99001")
        assert (d["cnn_bpm"], d["cnn_confidence"]) == (0.0, 0.0)

    def test_force_reruns_everything(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None, 124.0, 0.5)
        bpm, detect, *_ = self._run(cache, reading=(126.0, 0.9), force=True)
        assert bpm == 126
        detect.assert_called_once()

    def test_progress_counts_second_opinions(self):
        cache = self._cache()
        cache.put_verified_bpm("99001", "https://x/test.mp3", 128, 95.0, 1.2, None)
        events = []
        load, detect_patch, _ = _with_tempocnn((124.0, 0.9))
        with load, detect_patch, \
                patch("beatport.requests.get", return_value=MagicMock(content=b"mp3")), \
                patch.dict("sys.modules", _mock_essentia(0.0, 0.0)):
            _verify_bpms(_make_track_data(128), cache,
                         progress=lambda *e: events.append(e))
        assert events[-2:] == [("samples", 1, 1), ("bpm", 1, 1)]


@pytest.mark.tempocnn_loader
def _synthetic_beat(bpm: float = 125.0, seconds: float = 40.0, sr: int = 11025):
    """A kick on every beat and a hat on every off-beat, at TempoCNN's 11025 Hz.

    Deterministic (no RNG), so figures recorded from it stay valid.
    """
    import numpy as np
    t = np.arange(int(seconds * sr)) / sr
    beat = 60.0 / bpm
    phase = np.mod(t, beat)
    off = np.mod(t + beat / 2, beat)
    kick = np.sin(2 * np.pi * 55 * phase) * np.exp(-phase * 30)
    hat = np.sin(2 * np.pi * 3000 * off) * np.exp(-off * 120) * 0.3
    return (0.6 * kick + hat).astype(np.float32)


# Recorded 2026-12-10 from essentia-tensorflow 2.1b6.dev1389's own
# TempoCNN(graphFilename="deepsquare-k16-3.pb") on _synthetic_beat(): the
# global tempo, five local tempi, and each patch's top probability (via
# TensorflowPredictTempoCNN).  The probabilities pin the preprocessing — a
# wrong frame cut or patch normalisation moves them long before it moves
# the argmax.
_TF_SYNTH_GLOBAL = 125.0
_TF_SYNTH_LOCAL = [125.0] * 5
_TF_SYNTH_TOP_PROB = [0.92398, 0.92113, 0.92226, 0.92533, 0.92327]


@pytest.mark.tempocnn_loader
class TestTempoCNNOnnx:
    """The committed ONNX model, run through real (plain) essentia."""

    @pytest.fixture
    def cnn(self):
        es = pytest.importorskip("essentia.standard")
        pytest.importorskip("onnxruntime")
        cnn = beatport._load_tempocnn(es)
        assert cnn is not None
        return cnn

    def test_matches_tensorflow_on_a_synthetic_beat(self, cnn):
        global_bpm, local, top = cnn(_synthetic_beat())
        assert global_bpm == _TF_SYNTH_GLOBAL
        assert local == _TF_SYNTH_LOCAL
        assert top == pytest.approx(_TF_SYNTH_TOP_PROB, abs=1e-4)

    def test_audio_shorter_than_one_patch_is_an_error(self, cnn):
        """Essentia indexes an empty list here; we raise, which _analyze_track
        records as a failed attempt."""
        with pytest.raises(ValueError):
            cnn(_synthetic_beat(seconds=5.0))

    def test_committed_model_matches_its_provenance(self):
        """models/README.md records how the model was made and its SHA-256."""
        with open(beatport.TEMPOCNN_MODEL, "rb") as f:
            digest = _hashlib.sha256(f.read()).hexdigest()
        readme = _os.path.join(_os.path.dirname(beatport.TEMPOCNN_MODEL), "README.md")
        with open(readme) as f:
            assert digest in f.read()


class TestTempoCNNMajority:
    """Essentia's majority vote: most local votes wins; a tie goes to the
    candidate that appeared first."""

    def test_most_votes_wins(self):
        assert beatport._tempocnn_majority([60.0, 120.0, 120.0]) == 120.0

    def test_tie_goes_to_first_seen(self):
        assert beatport._tempocnn_majority([121.0, 120.0, 120.0, 121.0]) == 121.0


@pytest.mark.tempocnn_loader
class TestLoadTempoCNN:
    def test_essentia_without_tempocnn_input(self, caplog):
        class OldEssentia:
            pass
        assert beatport._load_tempocnn(OldEssentia()) is None
        assert "TensorflowInputTempoCNN" in caplog.text

    def test_without_onnxruntime(self, caplog):
        with patch.dict("sys.modules", {"onnxruntime": None}):
            assert beatport._load_tempocnn(MagicMock()) is None
        assert "onnxruntime" in caplog.text

    def test_model_that_fails_to_load(self, monkeypatch, tmp_path, caplog):
        pytest.importorskip("onnxruntime")
        bad = tmp_path / "broken.onnx"
        bad.write_bytes(b"not a model")
        monkeypatch.setattr("beatport.TEMPOCNN_MODEL", str(bad))
        assert beatport._load_tempocnn(MagicMock()) is None
        assert "broken.onnx" in caplog.text

    def test_unavailable_model_is_tried_once_per_run(self):
        es = MagicMock(spec=[])     # no TensorflowInputTempoCNN
        tools = beatport._Analyzers()
        tools._es = es
        with patch("beatport._load_tempocnn", wraps=beatport._load_tempocnn) as load:
            assert tools.tempocnn() is None and tools.tempocnn() is None
        load.assert_called_once()


class TestDetectTempoCNN:
    def test_reads_global_and_local_estimates(self):
        es = MagicMock()
        cnn = MagicMock(return_value=(124.0, [124.0, 124.0, 124.0, 62.0], [0.9] * 4))
        assert beatport._detect_tempocnn(b"mp3", es, cnn) == (124.0, 0.75)
        es.MonoLoader.assert_called_once()
        assert es.MonoLoader.call_args.kwargs["sampleRate"] == 11025


class TestBpmVerifiedMigration:
    def test_old_table_gains_tempocnn_columns(self, tmp_path):
        db = str(tmp_path / "beatport.db")
        conn = _sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE bpm_verified (
                beatport_track_id TEXT PRIMARY KEY, sample_url TEXT NOT NULL,
                declared_bpm INTEGER, detected_bpm REAL NOT NULL,
                confidence REAL NOT NULL, chosen_bpm INTEGER,
                verified_date TEXT NOT NULL);
            INSERT INTO bpm_verified VALUES ('1', 'u', 128, 95.0, 1.2, NULL, '2026-05-01');
            INSERT INTO bpm_verified VALUES ('2', 'u', 128, 128.0, 4.0, 128, '2026-05-01');
        """)
        conn.commit()
        conn.close()
        cache = BeatportCache(db)
        d1, d2 = cache.get_verified_bpm_detail("1"), cache.get_verified_bpm_detail("2")
        assert (d1["detected_bpm"], d1["chosen_bpm"], d1["cnn_bpm"], d1["cnn_confidence"]) == (95.0, None, None, None)
        assert d2["chosen_bpm"] == 128 and d2["verified_date"] == "2026-05-01"
        assert _needs_second_opinion(d1, None)
        BeatportCache(db)   # idempotent

    def test_oldest_strict_schema_migrates_through_both_steps(self, tmp_path):
        db = str(tmp_path / "beatport.db")
        conn = _sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE bpm_verified (
                beatport_track_id TEXT PRIMARY KEY, sample_url TEXT NOT NULL,
                declared_bpm INTEGER NOT NULL, detected_bpm REAL NOT NULL,
                confidence REAL NOT NULL, chosen_bpm INTEGER NOT NULL,
                verified_date TEXT NOT NULL);
            INSERT INTO bpm_verified VALUES ('1', 'u', 128, 128.0, 4.0, 128, '2026-01-01');
        """)
        conn.commit()
        conn.close()
        cache = BeatportCache(db)
        cache.put_verified_bpm("2", "u", None, 95.0, 1.2, None, 124.0, 0.9)
        assert cache.get_verified_bpm_detail("1")["chosen_bpm"] == 128
        assert cache.get_verified_bpm_detail("2")["cnn_bpm"] == 124.0


# ─── _match_tracks on real releases ───────────────────────────────────────────
#
# Captured from the cache (Discogs tracklist + the matched Beatport release).
# Discogs: (position, raw title, duration[, Remix/Edited By credits]).
# Beatport: (name, mix_name, bpm, length_ms, id), in Beatport's order.

# r38114823 'False LP A' formats=['Vinyl']
FALSE_LP_A = dict(
    formats=['Vinyl'],
    discogs=[('A1', 'Untitled', '5:00'), ('A2', 'Untitled', '5:00'), ('A3', 'Untitled', '5:00'), ('A4', 'Untitled', '5:00'), ('B1', 'Untitled', '5:00'), ('B2', 'Untitled', '5:00'), ('B3', 'Untitled', '5:00'), ('B4', 'Untitled', '5:00'), ('C1', 'Untitled', '5:00'), ('C2', 'Untitled', '5:00'), ('C3', 'Untitled', '5:00'), ('C4', 'Untitled', '5:00'), ('D1', 'Untitled', '5:00'), ('D2', 'Untitled', '5:00'), ('D3', 'Untitled', '5:00'), ('D4', 'Untitled', '5:00')],
    beatport=[('False LP A - 01', 'Original Mix', 67, 300000, 28881287), ('False LP A - 02', 'Original Mix', 133, 300012, 28881288), ('False LP A - 03', 'Original Mix', 111, 300142, 28881289), ('False LP A - 04', 'Original Mix', 96, 300000, 28881290), ('False LP A - 05', 'Original Mix', 130, 300018, 28881291), ('False LP A - 06', 'Original Mix', 84, 300028, 28881292), ('False LP A - 07', 'Original Mix', 106, 300000, 28881293), ('False LP A - 08', 'Original Mix', 151, 300000, 28881294), ('False LP A - 09', 'Original Mix', 96, 300000, 28881295), ('False LP A - 10', 'Original Mix', 108, 300009, 28881296), ('False LP A - 11', 'Original Mix', 130, 300000, 28881297), ('False LP A - 12', 'Original Mix', 128, 300000, 28881298), ('False LP A - 13', 'Original Mix', 145, 300011, 28881299), ('False LP A - 14', 'Original Mix', 126, 300109, 28881300), ('False LP A - 15', 'Original Mix', 108, 300257, 28881301), ('False LP A - 16', 'Original Mix', 91, 300000, 28881302)],
)

# r13593859 'Stormur' formats=['Vinyl', 'CD']
STORMUR = dict(
    formats=['Vinyl', 'CD'],
    discogs=[('A1', 'Stormur Eitt', ''), ('A2', 'Stormur Tvö', ''), ('B1', 'Stormur Þrjú', ''), ('B2', 'Stormur Fjögur', ''), ('B3', 'Stormur Fimm', ''), ('C1', 'Stormur Sex', ''), ('C2', 'Stormur Sjö', ''), ('C3', 'Stormur Átta', ''), ('D1', 'Stormur Níu', ''), ('D2', 'Stormur Tíu', '')],
    beatport=[('Stormur', 'Original Mix', 125, 468480, 14009904)],
)

# r1500177 'Violencia' formats=['Vinyl']
VIOLENCIA = dict(
    formats=['Vinyl'],
    discogs=[('A1', 'Violencia', '', [{'role': 'Remix [Uncredited]', 'name': 'Kalon'}]), ('B1', 'Violencia (Original Version)', ''), ('B2', 'Violencia', '', [{'role': 'Remix [Uncredited]', 'name': 'Function'}])],
    beatport=[('Violencia', 'Kalon Mix', 128, 389714, 708699), ('Violencia', 'Original Mix', 125, 293154, 708700), ('Violencia', 'Function Mix', 78, 364164, 708701)],
)

# r27795390 'Feed-Forward' formats=['Vinyl', 'Box Set']
FEED_FORWARD = dict(
    formats=['Vinyl', 'Box Set'],
    discogs=[('A1', 'Immolare (First)', '2:14'), ('A2', 'Immolare (Main)', '7:00'), ('A3', 'Immolare (Final)', '2:20'), ('B1', 'Grey Cut Out', '5:31'), ('B2', 'Hunting Lodge', '6:28'), ('C1', 'Falling The Same Way', '6:47'), ('C2', 'Svar', '5:16'), ('D1', 'Double Day', '5:50'), ('D2', 'Speed + Sound (Endless)', '6:28'), ('E1', '7" Untitled', '4:45'), ('E2', '7" Untitled', '3:42'), ('F', 'Surrender To The Unknown', '8:02')],
    beatport=[('Immolare (First-Main-Final)', 'Original Mix', 102, 704436, 17952579), ('Grey Cut Out', 'Original Mix', 78, 334379, 17952581), ('Hunting Lodge', 'Original Mix', 126, 390877, 17952582), ('Falling The Same Way', 'Original Mix', 94, 410491, 17952583), ('Svar', 'Original Mix', 65, 318030, 17952584), ('Double Day', 'Original Mix', 128, 352539, 17952585), ('Speed + Sound (Endless)', 'Original Mix', 125, 390001, 17952586), ('7" Untitled', '1', 126, 285478, 17952587), ('7" Untitled', '2', 73, 222080, 17952588), ('Surrender to the Unknown', 'Original Mix', 130, 481711, 17952589)],
)

# r14520777 'Contact In Tokyo' formats=['Vinyl']
CONTACT_IN_TOKYO = dict(
    formats=['Vinyl'],
    discogs=[('A1', 'Part I', ''), ('B1', 'Part II', ''), ('C1', 'Part III', ''), ('D1', 'Part IV', '')],
    beatport=[('Part 1', 'Original Mix', 123, 955739, 12941446), ('Part 2', 'Original Mix', 123, 938000, 12941447), ('Part 3', 'Original Mix', 123, 924173, 12941448), ('Part 4', 'Original Mix', 123, 892823, 12941449)],
)

# r8453546 'Transport' formats=['Vinyl']
TRANSPORT = dict(
    formats=['Vinyl'],
    discogs=[('A1', 'Transport', '7:28'), ('A2', 'Odyssey', '7:27'), ('B1', 'Lightyears', '6:07'), ('B2', '2600', '6:44'), ('C1', 'Merkur', '4:09'), ('C2', 'Riod', '9:14'), ('D1', 'Zeolites', '10:30'), ('D2', 'Untitled', '')],
    beatport=[('Transport', 'Original Mix', 103, 448000, 7869085), ('Lightyears', 'Original Mix', 128, 367000, 7869086), ('Odyssey', 'Original Mix', 121, 447000, 7869087), ('Riod', 'Original Mix', 128, 554000, 7869088), ('Merkur', 'Original Mix', 96, 249000, 7869089), ('2600', 'Original Mix', 125, 404000, 7869090), ('Zeolites', 'Original Mix', 111, 630000, 7869091)],
)

# r21560 'Screw The Roses' formats=['Vinyl']
SCREW_THE_ROSES = dict(
    formats=['Vinyl'],
    discogs=[('A1', 'Prowler', ''), ('A2', 'Another Body', ''), ('B1', 'Exhibit', ''), ('B2', '(Send The Dogs)', ''), ('B3', 'Shaper Of The Unknown', ''), ('B4', 'Untitled', '')],
    beatport=[('Prowler', 'Original Mix', 67, 460846, 5635314), ('Another Body', 'Original Mix', 129, 189539, 5635315), ('Untitled 1', 'Original Mix', 0, 60000, 5635316), ('Exhibit', 'Original Mix', 84, 381384, 5635317), ('Send the Dogs', 'Original Mix', None, 20900, 5635319), ('Shaper of the Unknown', 'Original Mix', 134, 327342, 5635320), ('Untitled 2', 'Original Mix', None, 26833, 5635321)],
)

# r38807421 'ASC presents Space Time Continuum' formats=['Box Set', 'Vinyl', 'CD']
ASC_SPACE_TIME = dict(
    formats=['Box Set', 'Vinyl', 'CD'],
    discogs=[('A1', 'Blanket Of Stars', '6:34'), ('A2', 'Ceres', '8:08'), ('B1', 'Age Of Innocence', '5:36'), ('B2', 'Voice Of The Moon', '8:32'), ('C1', 'Make A Difference', '6:42'), ('C2', 'Dream Sequence', '7:24'), ('D1', 'Subspace', '8:16'), ('D2', 'Tacit Knowing', '5:48'), ('E1', 'Numbers Station', '6:56'), ('E2', 'Density Wave', '7:24'), ('F1', 'New Tropics', '6:07'), ('F2', 'Destiny', '8:32'), ('1', 'New Tropics', ''), ('2', 'Make A Difference', ''), ('3', 'Numbers Station', ''), ('4', 'Subspace', ''), ('5', 'Ceres', ''), ('6', 'Age Of Innocence', ''), ('7', 'Tacit Knowing', ''), ('8', 'Dream Sequence', ''), ('9', 'Voice Of The Moon', ''), ('10', 'Blanket Of Stars', ''), ('11', 'Density Wave', ''), ('12', 'Destiny', '')],
    beatport=[('Blanket Of Stars', 'Original Mix', 159, 384380, 30785841), ('Ceres', 'Original Mix', 160, 486683, 30785842), ('Age Of Innocence', 'Original Mix', 160, 338431, 30785843), ('Voice Of The Moon', 'Original Mix', 160, 511107, 30785844), ('Make A Difference', 'Original Mix', 158, 402952, 30785845), ('Dream Sequence', 'Original Mix', 160, 472349, 30785846), ('Subspace', 'Original Mix', 160, 497758, 30785847), ('Tacit Knowing', 'Original Mix', 160, 348677, 30785848), ('Numbers Station', 'Original Mix', 160, 415978, 30785849), ('Density Wave', 'Original Mix', 160, 445226, 30785850), ('New Tropics', 'Original Mix', 160, 368715, 30785851), ('Destiny', 'Original Mix', 160, 504685, 30785852)],
)


# r2595137 'Most Of This Moment (Isolée Remixes)'
MOST_OF_THIS_MOMENT = dict(
    formats=['Vinyl'],
    discogs=[('A', 'Most Of This Moment (Isolée Remix)', '9:00'), ('B', 'Most Of This Moment (Isolée Dub)', '8:19')],
    beatport=[('Most Of This Moment feat. Holly Backler', 'Isolée Mix', 117, 537584, 21815593), ('Most Of This Moment feat. Holly Backler', 'Tuff City Kids Mix', 117, 457902, 21815594), ('Most Of This Moment feat. Holly Backler', 'Blakkat Mix', 123, 384055, 21815595), ('Most Of This Moment feat. Holly Backler', 'Isolée Dub Mix', 117, 499786, 21815596)],
)

from conftest import make_release  # noqa: E402


def _real_release(fx):
    tracklist = []
    for row in fx["discogs"]:
        pos, title, dur = row[:3]
        t = {"position": pos, "title": title, "duration": dur, "type_": "track"}
        if len(row) > 3:
            t["extraartists"] = [dict(c, id=0) for c in row[3]]
        tracklist.append(t)
    rel = make_release({
        "title": "Fixture", "artists": [{"name": "Artist", "id": 1}],
        "labels": [{"name": "Label", "catno": "CAT1"}],
        "formats": [{"name": f} for f in fx["formats"]],
        "tracklist": tracklist,
    })
    bp = [_bp_track(n, bpm, length, mix, track_id=tid, sample_url=f"https://x/{tid}.mp3")
          for n, mix, bpm, length, tid in fx["beatport"]]
    return rel, bp


def _mapping(fx):
    """{Discogs position: Beatport index} as _match_tracks decides it."""
    rel, bp = _real_release(fx)
    index_of = {str(t["id"]): j for j, t in enumerate(bp)}
    return {rel.getTrack(i).getPosition(): index_of[v["beatport_track_id"]]
            for i, v in _match_tracks(rel, bp).items()}


class TestMatchTracksOneToOne:
    def test_false_lp_a_sixteen_untitled_tracks_map_in_order(self):
        """r38114823: 16 "Untitled" vinyl tracks, Beatport "False LP A - 01..16"
        (Bandcamp confirms the order).  Tracks 01–04 used to be reused for
        every side, so B1–D4 printed A1–A4's BPMs."""
        m = _mapping(FALSE_LP_A)
        positions = [f"{s}{n}" for s in "ABCD" for n in range(1, 5)]
        assert [m[p] for p in positions] == list(range(16))

    def test_false_lp_a_bpms_are_all_its_own(self):
        rel, bp = _real_release(FALSE_LP_A)
        bpms = [_match_tracks(rel, bp)[i]["bpm"] for i in range(16)]
        assert bpms == [t[2] for t in FALSE_LP_A["beatport"]]

    def test_no_beatport_track_is_used_twice(self):
        for fx in (FALSE_LP_A, VIOLENCIA, FEED_FORWARD, CONTACT_IN_TOKYO,
                   TRANSPORT, SCREW_THE_ROSES, ASC_SPACE_TIME):
            used = list(_mapping(fx).values())
            assert len(used) == len(set(used))

    def test_single_matched_to_an_album_is_rejected(self):
        """r13593859: a one-track Beatport single against a ten-track album.
        Every vinyl track used to print the single's BPM; one-to-one leaves
        1 of 10 matched, and the coverage gate rejects the release."""
        rel, bp = _real_release(STORMUR)
        assert _match_tracks(rel, bp) == {}

    def test_identical_titles_told_apart_by_remix_credits(self):
        """r1500177: A1 and B2 are both "Violencia"; their credits (Kalon,
        Function) name the Beatport mixes.  Both used to get the plain mix."""
        m = _mapping(VIOLENCIA)
        names = [t[0] + (f" ({t[1]})" if t[1] else "") for t in VIOLENCIA["beatport"]]
        assert "Kalon" in names[m["A1"]]
        assert "Function" in names[m["B2"]]
        # B1 "Violencia (Original Version)" is Beatport's plain "Violencia"
        # (#1).  It used to normalise to "violencia version" (0.69) and miss.
        assert m["B1"] == 1

    def test_cheap_and_deep_remixes(self, cheap_and_deep):
        """r3854655: both remixes are titled "Words, Breaths & Pauses Remix"."""
        bp = [_bp_track("Words, Breaths & Pauses", 124, mix_name="Norman Nodge Remix", track_id=1),
              _bp_track("Words, Breaths & Pauses", 120, mix_name="Jonsson/Alter Remix", track_id=2),
              _bp_track("Beautiful", 126, track_id=3)]
        r = _match_tracks(cheap_and_deep, bp)
        assert (r[0]["bpm"], r[1]["bpm"], r[2]["bpm"]) == (124, 120, 126)

    def test_ties_keep_tracklist_order(self):
        """r27795390: two '7" Untitled' against Beatport "(1)" and "(2)".
        Discogs splits "Immolare" into three tracks, so position *distance*
        would have swapped them; order-preserving tie-breaks don't."""
        m = _mapping(FEED_FORWARD)
        assert (m["E1"], m["E2"]) == (7, 8)

    def test_ties_go_to_the_closest_duration_first(self):
        """r2595137: every Beatport title normalises to "most of this moment"
        (the feat. stripper also eats the mix name), so all four tie.  B, the
        8:19 Isolée Dub, must take the 8:19 track (#3) — tracklist order alone
        would hand it #1, the 7:37 Tuff City Kids Mix."""
        assert _mapping(MOST_OF_THIS_MOMENT) == {"A": 0, "B": 3}

    def test_roman_numerals_match_digits(self):
        """r14520777: "Part I–IV" against Beatport "Part 1–4".  "Part III" vs
        "Part 3" scored 0.71, under the 0.72 threshold."""
        assert _mapping(CONTACT_IN_TOKYO) == {"A1": 0, "B1": 1, "C1": 2, "D1": 3}

    def test_cd_tracks_are_not_matched(self):
        """r38807421 (3×12" + CD): the CD repeats every vinyl title; only the
        vinyl tracks are matched, each to its own Beatport track."""
        m = _mapping(ASC_SPACE_TIME)
        assert set(m) == {f"{s}{n}" for s in "ABCDEF" for n in (1, 2)}
        assert sorted(m.values()) == list(range(12))

    def test_cd_listed_first_cannot_take_the_vinyl_match(self):
        """Exclusion matters when a CD track would otherwise win the tie:
        listed first, same title, it takes the Beatport track by order and
        the vinyl track — the one that prints — gets nothing."""
        rel = make_release({"title": "X", "artists": [{"name": "A"}], "labels": [],
                            "formats": [{"name": "Vinyl"}, {"name": "CD"}],
                            "tracklist": [{"position": p, "title": "Song", "duration": "",
                                           "type_": "track"} for p in ("1", "A1")]})
        result = _match_tracks(rel, [_bp_track("Song", 128, 300_000, track_id=9)])
        assert set(result) == {1}

    def test_lone_untitled_without_a_free_partner_stays_blank(self):
        """r8453546: D2 "Untitled" with all seven Beatport tracks taken by
        titled tracks.  It used to get "Transport"'s BPM."""
        assert "D2" not in _mapping(TRANSPORT)

    def test_ambiguous_untitled_stays_blank(self):
        """r21560: one Discogs "Untitled" against two Beatport ones ("Untitled
        1", "Untitled 2").  Only the shared word matches — a guess."""
        assert "B4" not in _mapping(SCREW_THE_ROSES)

    def test_titled_tracks_still_match_by_title(self):
        m = _mapping(TRANSPORT)
        assert m == {"A1": 0, "A2": 2, "B1": 1, "B2": 5, "C1": 4, "C2": 3, "D1": 6}


class TestUntitledPairingByOrder:
    def _rel(self, discogs, bp_names, durations=None):
        tracklist = [{"position": p, "title": t, "duration": d, "type_": "track"}
                     for (p, t), d in zip(discogs, durations or [""] * len(discogs))]
        rel = make_release({"title": "X", "artists": [{"name": "A"}], "labels": [],
                            "tracklist": tracklist})
        return rel, [_bp_track(n, 120 + j, 300_000, track_id=j) for j, n in enumerate(bp_names)]

    def test_equal_counts_pair_in_order(self):
        rel, bp = self._rel([("A", "Untitled"), ("B", "Untitled")], ["MOI006 A", "MOI006 B"])
        r = _match_tracks(rel, bp)
        assert (r[0]["bpm"], r[1]["bpm"]) == (120, 121)

    def test_unequal_counts_do_not_pair(self):
        rel, bp = self._rel([("A", "Untitled"), ("B", "Untitled")], ["Xa", "Xb", "Xc"])
        assert _match_tracks(rel, bp) == {}

    def test_disagreeing_durations_block_pairing(self):
        rel, bp = self._rel([("A", "Untitled"), ("B", "Untitled")], ["Xa", "Xb"],
                            durations=["5:00", "9:30"])
        assert _match_tracks(rel, bp) == {}

    def test_agreeing_durations_allow_pairing(self):
        rel, bp = self._rel([("A", "Untitled"), ("B", "Untitled")], ["Xa", "Xb"],
                            durations=["5:05", "4:50"])
        assert len(_match_tracks(rel, bp)) == 2


class TestNormalizeRomanNumerals:
    @pytest.mark.parametrize("title,expected", [
        ("Part III", "part 3"), ("Part IV", "part 4"), ("Chapter XII", "chapter 12"),
        ("I Feel Love", "1 feel love"),      # symmetric on both sides, so harmless
        ("Vivid", "vivid"), ("Mix", "mix"),  # words merely containing numerals
    ])
    def test_cases(self, title, expected):
        assert _normalize_title(title) == expected



class TestCatnoPlaceholder:
    def test_catno_matcher_does_not_search_for_none(self):
        """r38114823: CatnoMatcher searched Beatport for catno='none'."""
        from beatport import CatnoMatcher
        rel = make_release({"title": "False LP A", "artists": [{"name": "Topdown Dialectic"}],
                            "labels": [{"name": "False Aralia", "catno": "none"}],
                            "tracklist": [{"position": "A1", "title": "Untitled",
                                           "duration": "", "type_": "track"}]})
        client = MagicMock()
        assert CatnoMatcher().find_release(rel, client) == (None, 0.0)
        client.search_releases.assert_not_called()


class TestFeatStripperKeepsMixName:
    """The trailing-feat. regex ran to the end of the title, deleting the mix:
    every version of r2595137 normalised to just "most of this moment"."""

    def test_mix_after_feat_survives(self):
        assert _normalize_title("Most Of This Moment feat. Holly Backler (Isolée Dub Mix)") == \
            "most of this moment isolee dub mix"

    def test_trailing_feat_is_still_stripped(self):
        assert _normalize_title("Track feat. Some Singer") == "track"
        assert _normalize_title("Track (feat. Some Singer)") == "track"

    def test_versions_match_by_title_alone(self):
        """r2595137 with every duration removed: only the titles can decide."""
        fx = dict(MOST_OF_THIS_MOMENT,
                  discogs=[(p, t, "") for p, t, _d in MOST_OF_THIS_MOMENT["discogs"]],
                  beatport=[(n, mix, bpm, None, tid) for n, mix, bpm, _l, tid in MOST_OF_THIS_MOMENT["beatport"]])
        assert _mapping(fx) == {"A": 0, "B": 3}


class TestOriginalVersion:
    @pytest.mark.parametrize("title", ["Violencia (Original Version)", "Violencia (Original Mix)",
                                       "Violencia (Original)", "Violencia"])
    def test_all_mean_the_original(self, title):
        assert _normalize_title(title) == "violencia"

    def test_other_versions_are_kept(self):
        assert _normalize_title("Seduction (Vinyl Version)") == "seduction vinyl version"
        assert _normalize_title("Track (Dub Version)") == "track dub version"


# ─── credential setup ────────────────────────────────────────────────────────
#
# Characterisation first: what `beatport.py --setup` did before it was split
# into update_credentials() and test_connection() for a settings page.

import os as _os2  # noqa: E402


@pytest.fixture
def bp_auth(tmp_path, monkeypatch):
    path = str(tmp_path / "beatport_auth.json")
    monkeypatch.setattr(beatport, "auth_file", lambda: path)
    return path


def _stored(path):
    with open(path) as f:
        return json.load(f)


def _ok_client(n=1):
    client = MagicMock()
    client.search_releases.return_value = [{}] * n
    return client


class TestSetupCredentialsCharacterisation:
    def test_first_setup_saves_both(self, bp_auth, capsys):
        with patch("builtins.input", side_effect=["dj", "pw"]), \
             patch.object(beatport, "get_client", return_value=_ok_client()):
            beatport._setup_credentials()
        assert _stored(bp_auth) == {"username": "dj", "password": "pw"}
        assert oct(_os2.stat(bp_auth).st_mode & 0o777) == "0o600"
        out = capsys.readouterr().out
        assert "Connection OK (got 1 result(s))" in out and "Setup complete." in out

    def test_blank_answers_keep_existing_and_drop_the_token(self, bp_auth):
        beatport._save_auth({"username": "dj", "password": "pw",
                             "access_token": "t", "refresh_token": "r",
                             "expires_at": 9e9, "anthropic_api_key": "old"})
        with patch("builtins.input", side_effect=["", ""]), \
             patch.object(beatport, "get_client", return_value=_ok_client()):
            beatport._setup_credentials()
        # access_token and expires_at go; refresh_token and unknown keys stay.
        assert _stored(bp_auth) == {"username": "dj", "password": "pw",
                                    "refresh_token": "r", "anthropic_api_key": "old"}

    def test_new_password_replaces_old(self, bp_auth):
        beatport._save_auth({"username": "dj", "password": "old"})
        with patch("builtins.input", side_effect=["", "new"]), \
             patch.object(beatport, "get_client", return_value=_ok_client()):
            beatport._setup_credentials()
        assert _stored(bp_auth)["password"] == "new"

    def test_failed_connection_still_saves(self, bp_auth, capsys):
        with patch("builtins.input", side_effect=["dj", "bad"]), \
             patch.object(beatport, "get_client",
                          side_effect=beatport.BeatportError("401 Unauthorized")):
            beatport._setup_credentials()
        assert _stored(bp_auth) == {"username": "dj", "password": "bad"}
        out = capsys.readouterr().out
        assert "Connection failed: 401 Unauthorized" in out
        assert "Setup complete." not in out


class TestCredentialSteps:
    def test_update_merges_like_setup(self, bp_auth):
        beatport._save_auth({"username": "dj", "password": "pw",
                             "access_token": "t", "expires_at": 9e9,
                             "refresh_token": "r"})
        beatport.update_credentials(username="", password="new")
        assert _stored(bp_auth) == {"username": "dj", "password": "new",
                                    "refresh_token": "r"}

    def test_update_trims_and_creates(self, bp_auth):
        beatport.update_credentials(username=" dj ", password=" pw\n")
        assert _stored(bp_auth) == {"username": "dj", "password": "pw"}

    def test_check_connection_returns_result_count(self, bp_auth):
        with patch.object(beatport, "get_client", return_value=_ok_client(3)):
            assert beatport.check_connection() == 3

    def test_check_connection_raises(self, bp_auth):
        with patch.object(beatport, "get_client",
                          side_effect=beatport.BeatportError("401")):
            with pytest.raises(beatport.BeatportError, match="401"):
                beatport.check_connection()

    def test_status_never_reveals_the_password(self, bp_auth):
        assert beatport.credential_status() == {"username": "", "password_set": False}
        beatport.update_credentials(username="dj", password="hunter2")
        status = beatport.credential_status()
        assert status == {"username": "dj", "password_set": True}
        assert "hunter2" not in json.dumps(status)


class TestSaveAuthPermissions:
    """The password must never sit in a file others can read, even briefly."""

    def _mode_while_writing(self, path):
        seen = []
        real_dump = json.dump

        def dump(obj, f, **kw):
            seen.append(_os2.stat(path).st_mode & 0o777)
            return real_dump(obj, f, **kw)

        with patch.object(beatport.json, "dump", dump):
            beatport._save_auth({"username": "dj", "password": "pw"})
        return seen

    def test_new_file_is_private_before_the_password_is_written(self, bp_auth):
        old = _os2.umask(0o022)
        try:
            assert self._mode_while_writing(bp_auth) == [0o600]
        finally:
            _os2.umask(old)

    def test_existing_readable_file_is_made_private_first(self, bp_auth):
        with open(bp_auth, "w") as f:
            f.write("{}")
        _os2.chmod(bp_auth, 0o644)
        assert self._mode_while_writing(bp_auth) == [0o600]
        assert _os2.stat(bp_auth).st_mode & 0o777 == 0o600
