"""Beatport BPM lookup for Discogs releases.

Public API
----------
    matcher = BeatportMatcher()
    bpms = matcher.find_bpms(discogs_release)
    # bpms: dict mapping discogs track index (0-based) -> bpm (int)
    #       only includes tracks where a confident match was found

Configuration
-------------
Credentials are stored in ~/.discogstool/beatport_auth.json:
    {
        "username": "...",
        "password": "...",
        "access_token": "...",
        "refresh_token": "...",
        "expires_at": 1234567890.0
    }

Run interactively to set up credentials:
    python3 beatport.py --setup
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
from abc import ABC, abstractmethod
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Callable, Sequence, TypedDict, cast
from urllib.parse import parse_qs, urlencode, urlparse

import requests

import util

if TYPE_CHECKING:
    from client_interface import DiscogsRelease, DiscogsTrack

log = logging.getLogger(__name__)


# ── Typed structures ───────────────────────────────────────────────────────────

class BeatportAuth(TypedDict, total=False):
    """Stored auth config in ~/.discogstool/beatport_auth.json."""
    username: str
    password: str
    access_token: str
    refresh_token: str
    expires_at: float
    anthropic_api_key: str
    anthropic_model: str    # defaults to claude-haiku-4-5-20251001


class _BeatportSearchResultRequired(TypedDict):
    id: int


class BeatportSearchResult(_BeatportSearchResultRequired, total=False):
    """One entry from a Beatport catalog search."""
    name: str
    catalog_number: str
    publish_date: str   # e.g. "2010-03-15"


class BeatportTrack(TypedDict, total=False):
    """Track object returned by Beatport track/release-tracks endpoints."""
    id: int
    name: str
    mix_name: str
    bpm: int
    length_ms: int
    sample_url: str         # LOFI preview MP3 on Beatport CDN
    sample_start_ms: int
    sample_end_ms: int


class _BeatportReleaseRequired(TypedDict):
    id: int
    name: str


class BeatportRelease(_BeatportReleaseRequired, total=False):
    """Release object returned by Beatport release endpoint."""
    catalog_number: str
    publish_date: str
    tracks: list[BeatportTrack]


# ── API endpoints ──────────────────────────────────────────────────────────────

_API_BASE = "https://api.beatport.com/v4"
_HTTP_TIMEOUT = 30

# ── Regex patterns (from beets-beatport4) ─────────────────────────────────────

_SCRIPT_SRC_RE = re.compile(r"src=.(.*js)")
_CLIENT_ID_RE = re.compile(r"API_CLIENT_ID: '(.*)'")
_HTML_P_RE = re.compile(r"<p>(.*)</p>")

# ── Matching thresholds ────────────────────────────────────────────────────────

# Minimum SequenceMatcher ratio for catalog number similarity
CATNO_MIN_SCORE: float = 0.82

# Minimum title similarity (release-level)
TITLE_MIN_SCORE: float = 0.75

# Minimum title similarity when matching individual tracks
TRACK_MIN_SCORE: float = 0.72

# Minimum fraction of Discogs tracks that must match a Beatport track
TRACK_COVERAGE_MIN: float = 0.30

# Untitled Discogs tracks left over after title matching are paired with the
# leftover Beatport tracks in tracklist order — but only when both durations
# are known to agree within this many seconds (or aren't known).
UNTITLED_ORDER_MAX_GAP_S: float = 15.0

# Year-difference handling.
# Within YEAR_HARD_MAX years: score is penalised by YEAR_PENALTY_FACTOR per
# year of difference (e.g. diff=1 → ×0.85, diff=2 → ×0.72, diff=3 → ×0.61).
# Beyond YEAR_HARD_MAX: candidate is rejected outright.
# Rationale: digital releases often appear on Beatport 1-2 years after the
# vinyl release date recorded on Discogs, and some catalogue uploads are
# backdated differently across the two platforms.
YEAR_HARD_MAX: int = 3
YEAR_PENALTY_FACTOR: float = 0.85   # multiplied into score once per year of diff

# ── Cache TTLs (days) ──────────────────────────────────────────────────────────

RELEASE_CACHE_TTL_DAYS: int = 90
NOMATCH_TTL_DAYS: int = 30

# ── BPM verification thresholds ───────────────────────────────────────────────

# Minimum confidence from Essentia's RhythmExtractor2013 to accept a
# detection.  The confidence scale is typically 1-6; values below this
# mean the rhythm extractor was unsure and the BPM is discarded.
BPM_VERIFY_MIN_CONFIDENCE: float = 2.5

# Sane BPM range.  Detections outside this are discarded.
BPM_VERIFY_MIN: float = 40.0
BPM_VERIFY_MAX: float = 250.0

# When Essentia isn't confident, Beatport's declared BPM is used — but only if
# Essentia's own reading agrees with it, either at the same tempo or at one of
# the metrical errors beat trackers make (half/double time, 2/3 and 3/2 time,
# e.g. 80 or 106.6 for a 160 BPM drum & bass track).  Beatport alone is never
# trusted: the May 2026 policy change dropped it because its figures were wrong
# often enough.  Two independent sources agreeing is a different matter.
BPM_AGREE_RATIOS: tuple[tuple[float, str], ...] = (
    (1.0, "agrees with"), (0.5, "is half-time of"), (2.0, "is double-time of"),
    (2 / 3, "is 2/3-time of"), (1.5, "is 3/2-time of"),
)
BPM_AGREE_TOLERANCE: float = 0.03   # relative, per ratio

# TempoCNN (Schreiber & Müller, deepsquare-k16) is a second opinion, consulted
# only when the two steps above leave a track blank.  Its confidence is the
# fraction of its local (per ~12 s window) estimates that agree with the
# global one within TEMPOCNN_AGREE_TOLERANCE.  The 0.84 threshold comes from
# the 2026-11 detector survey: every blank it filled at or above 0.84 was
# backed by at least three independent detectors.
TEMPOCNN_MIN_CONFIDENCE: float = 0.84
TEMPOCNN_AGREE_TOLERANCE: float = 0.04

# The model runs on ONNX Runtime, from a copy in the repository converted from
# Essentia's deepsquare-k16-3.pb (models/README.md: provenance, licence, how to
# rebuild).  Running Essentia's own TempoCNN instead needs essentia-tensorflow,
# whose bundled TensorFlow is ~460 MB of a ~480 MB install.
TEMPOCNN_MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "models", "deepsquare-k16-3.onnx")
# Fixed by the model's training (Essentia's TensorflowPredictTempoCNN hardcodes
# them): 1024-sample frames, 512 hop, at 11025 Hz; 256-frame patches (~12 s),
# 128 frames apart; 256 output classes, the first being 30 BPM.
_TEMPOCNN_FRAME, _TEMPOCNN_HOP = 1024, 512
_TEMPOCNN_PATCH, _TEMPOCNN_PATCH_HOP = 256, 128
_TEMPOCNN_BPM_OFFSET = 30.0

# ── Auth config path ───────────────────────────────────────────────────────────

# Paths are resolved per call rather than at import.  As module constants they
# ran util.userfile() at import time, which both created ~/.discogstool as an
# import side effect and froze $HOME before any test could redirect it.

def auth_file() -> str:
    return util.userfile("beatport_auth.json")


def cache_file() -> str:
    return util.userfile("beatport.db")


def log_file() -> str:
    return util.userfile("beatport.log")


def __getattr__(name: str):
    """Keep the historical module-level path constants working (PEP 562)."""
    if name == "AUTH_FILE":
        return auth_file()
    if name == "CACHE_FILE":
        return cache_file()
    if name == "_LOG_FILE":
        return log_file()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ── File logger ───────────────────────────────────────────────────────────────

_file_handler_attached = False


def _attach_file_logger() -> None:
    """Attach a rotating file handler to the beatport module logger.

    Called on first BeatportMatcher instantiation.  All search queries,
    candidate scores, match decisions, and track-level BPM matches are
    written to ~/.discogstool/beatport.log at DEBUG level.

    The log rotates at 2 MB and keeps two backups (≤ 6 MB total).
    """
    global _file_handler_attached
    if _file_handler_attached:
        return
    _file_handler_attached = True

    handler = logging.handlers.RotatingFileHandler(
        log_file(),
        maxBytes=2 * 1024 * 1024,  # 2 MB per file
        backupCount=2,              # → .log  .log.1  .log.2  (max 6 MB)
        encoding="utf-8",
    )
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)


# ══════════════════════════════════════════════════════════════════════════════
# Normalisation helpers
# ══════════════════════════════════════════════════════════════════════════════

def _normalize_title(title: str) -> str:
    """Normalize a track/release title for fuzzy comparison.

    - Lowercase
    - Remove accents (NFD decompose, strip Mn category)
    - Strip "Original Mix" / "Original" suffix
    - Remove feat./ft. credits
    - Collapse punctuation and whitespace
    """
    if not title:
        return ""
    # NFD → strip combining marks
    title = unicodedata.normalize("NFD", title)
    title = "".join(c for c in title if unicodedata.category(c) != "Mn")
    title = title.lower()
    # Remove feat./ft. credits in parens or after dash
    title = re.sub(r"\(feat\.?.*?\)", "", title, flags=re.I)
    # …but only up to a bracket: "X feat. Y (Dub Mix)" must keep "(Dub Mix)".
    # Running to the end of the title made every version of r2595137
    # normalise to the same "most of this moment".
    title = re.sub(r"\bfeat\.?\s+[^()\[\]]*", "", title, flags=re.I)
    # Remove "Original Mix" / "Original" at end or in parens
    # "(Original Version)" means the same as "(Original Mix)": r1500177 B1
    # "Violencia (Original Version)" is Beatport's plain "Violencia", but
    # normalised to "violencia version" (0.69) it missed.
    title = re.sub(r"\(?original (?:mix|version)\)?", "", title, flags=re.I)
    title = re.sub(r"\boriginal\b", "", title, flags=re.I)
    # Collapse non-word chars
    title = re.sub(r"[^\w\s]", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    # Roman numerals as whole words → digits, so "Part III" meets Beatport's
    # "Part 3" (0.71 → 1.00; 0.71 was below TRACK_MIN_SCORE).  Applied to
    # both sides of every comparison, so an existing exact match can't break.
    return " ".join(_ROMAN.get(w, w) for w in title.split())


_ROMAN = {r: str(n) for n, r in enumerate(
    ("i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii"), 1)}


def _normalize_catno(catno: str) -> str:
    """Normalize a catalog number for fuzzy comparison.

    Steps applied (in order):
    1. NFD-decompose and strip Unicode combining marks (e.g. Ó → O, ü → u).
    2. Strip Unicode formatting/invisible characters such as zero-width spaces
       (category Cf: U+200B, U+FEFF, etc.) that sometimes appear in Discogs
       catalog number fields.
    3. Uppercase.
    4. Remove spaces and hyphens.
    5. Strip a trailing format-edition suffix that follows a digit:
       ``D`` (digital), ``LP``, ``EP``, ``CD``.
       This lets ``BLKRTZ050D`` match ``BLKRTZ050`` and ``INV345LP`` match
       ``INV345D`` (both normalise to ``INV345``).
    """
    if not catno:
        return ""
    # Step 1: remove accent combining marks
    catno = unicodedata.normalize("NFD", catno)
    catno = "".join(c for c in catno if unicodedata.category(c) != "Mn")
    # Step 2: remove invisible Unicode formatting characters (zero-width spaces etc.)
    catno = "".join(c for c in catno if unicodedata.category(c) != "Cf")
    # Step 3-4: uppercase and strip spaces / hyphens
    catno = re.sub(r"[\s\-]", "", catno.upper())
    # Step 5: strip trailing format suffix preceded by a digit
    catno = re.sub(r"(?<=\d)(D|LP|EP|CD)$", "", catno)
    return catno


def _strip_discogs_artist(artist: str) -> str:
    """Strip Discogs disambiguation suffixes before using artist in searches.

    Discogs appends (2), (3), … to artist names when multiple artists share
    the same name.  Beatport has no such convention, so searching for
    "Artist (2)" would yield no results.  Handles multiple artists in one
    string, e.g. "Artist A (2) & Artist B (3)" → "Artist A & Artist B".
    """
    return re.sub(r"\s*\(\d+\)", "", artist).strip()


def _similarity(a: str, b: str) -> float:
    """Return SequenceMatcher ratio between two strings."""
    return SequenceMatcher(None, a, b).ratio()


def _catno_similarity(a: str, b: str) -> float:
    return _similarity(_normalize_catno(a), _normalize_catno(b))


def _title_similarity(a: str, b: str) -> float:
    return _similarity(_normalize_title(a), _normalize_title(b))


# ══════════════════════════════════════════════════════════════════════════════
# Local cache (SQLite)
# ══════════════════════════════════════════════════════════════════════════════

class BeatportCache:
    """Persistent cache for Beatport API responses and match decisions.

    Tables
    ------
    release_cache
        Raw Beatport release data (tracks included), keyed by Beatport release
        ID.  Expires after RELEASE_CACHE_TTL_DAYS days.

    matches
        Confirmed Discogs→Beatport release matches, with confidence score and
        the matcher that made the decision.  Permanent (never expires).

    nomatches
        Discogs release IDs for which no Beatport match was found.  Expires
        after NOMATCH_TTL_DAYS days so we retry later (e.g. after the release
        appears on Beatport).

    bpm_verified
        Preview-audio measurements and the BPM decided from them, keyed by
        Beatport track ID.  Permanent.  ``cnn_bpm``/``cnn_confidence`` are
        NULL until TempoCNN has been consulted, which only happens for blanks;
        0.0/0.0 records an attempt that failed (e.g. no preview to download).
    """

    def __init__(self, db_path: str | None = None) -> None:
        # Resolved here, not as a default argument — defaults are evaluated at
        # import, which is exactly the side effect being removed.
        self._conn = sqlite3.connect(cache_file() if db_path is None else db_path)
        self._conn.row_factory = sqlite3.Row
        self._create_schema()

    def _create_schema(self) -> None:
        c = self._conn.cursor()
        c.executescript("""
            CREATE TABLE IF NOT EXISTS release_cache (
                beatport_id  TEXT PRIMARY KEY,
                fetched_date TEXT NOT NULL,
                data         TEXT NOT NULL  -- JSON
            );
            CREATE TABLE IF NOT EXISTS matches (
                discogs_id   TEXT PRIMARY KEY,
                beatport_id  TEXT NOT NULL,
                confidence   REAL NOT NULL,
                matcher      TEXT NOT NULL,
                matched_date TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS nomatches (
                discogs_id   TEXT PRIMARY KEY,
                checked_date TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bpm_verified (
                beatport_track_id TEXT PRIMARY KEY,
                sample_url        TEXT NOT NULL,
                declared_bpm      INTEGER,
                detected_bpm      REAL NOT NULL,
                confidence        REAL NOT NULL,
                chosen_bpm        INTEGER,
                verified_date     TEXT NOT NULL,
                cnn_bpm           REAL,
                cnn_confidence    REAL
            );
        """)
        # Migration: relax NOT NULL on declared_bpm / chosen_bpm for existing DBs.
        # SQLite doesn't support ALTER COLUMN, so we recreate the table if the old
        # strict schema is still in place (detected by a pragma on the column info).
        self._migrate_bpm_verified()
        self._add_tempocnn_columns()
        self._conn.commit()

    def _migrate_bpm_verified(self) -> None:
        """Recreate bpm_verified without NOT NULL on declared_bpm/chosen_bpm."""
        c = self._conn.cursor()
        cols = {row["name"]: row["notnull"]
                for row in c.execute("PRAGMA table_info(bpm_verified)")}
        # If either column still has NOT NULL, rebuild the table.
        if cols.get("declared_bpm") or cols.get("chosen_bpm"):
            c.executescript("""
                ALTER TABLE bpm_verified RENAME TO _bpm_verified_old;
                CREATE TABLE bpm_verified (
                    beatport_track_id TEXT PRIMARY KEY,
                    sample_url        TEXT NOT NULL,
                    declared_bpm      INTEGER,
                    detected_bpm      REAL NOT NULL,
                    confidence        REAL NOT NULL,
                    chosen_bpm        INTEGER,
                    verified_date     TEXT NOT NULL
                );
                INSERT INTO bpm_verified SELECT * FROM _bpm_verified_old;
                DROP TABLE _bpm_verified_old;
            """)

    def _add_tempocnn_columns(self) -> None:
        """Add the nullable TempoCNN columns to a bpm_verified that predates them.

        Runs after ``_migrate_bpm_verified``, whose rebuild produces the
        seven-column table.  Existing rows get NULL: TempoCNN not yet consulted.
        """
        c = self._conn.cursor()
        cols = {row["name"] for row in c.execute("PRAGMA table_info(bpm_verified)")}
        for col in ("cnn_bpm", "cnn_confidence"):
            if col not in cols:
                c.execute(f"ALTER TABLE bpm_verified ADD COLUMN {col} REAL")

    @staticmethod
    def _today() -> str:
        import datetime
        return str(datetime.date.today())

    @staticmethod
    def _days_since(date_str: str) -> int:
        import datetime
        d = datetime.date.fromisoformat(date_str)
        return (datetime.date.today() - d).days

    # ── release cache ──────────────────────────────────────────────────────────

    def get_release(self, beatport_id: str) -> BeatportRelease | None:
        """Return cached release data or None if absent/expired."""
        c = self._conn.cursor()
        c.execute(
            "SELECT fetched_date, data FROM release_cache WHERE beatport_id=?",
            (str(beatport_id),),
        )
        row = c.fetchone()
        if row is None:
            return None
        if self._days_since(row["fetched_date"]) > RELEASE_CACHE_TTL_DAYS:
            c.execute(
                "DELETE FROM release_cache WHERE beatport_id=?",
                (str(beatport_id),),
            )
            self._conn.commit()
            return None
        return cast(BeatportRelease, json.loads(row["data"]))

    def put_release(self, beatport_id: str, data: BeatportRelease) -> None:
        c = self._conn.cursor()
        c.execute(
            """INSERT OR REPLACE INTO release_cache
               (beatport_id, fetched_date, data) VALUES (?,?,?)""",
            (str(beatport_id), self._today(), json.dumps(data)),
        )
        self._conn.commit()

    # ── match cache ────────────────────────────────────────────────────────────

    def get_match(self, discogs_id: str) -> tuple[str, float, str] | None:
        """Return (beatport_id, confidence, matcher) or None."""
        c = self._conn.cursor()
        c.execute(
            "SELECT beatport_id, confidence, matcher FROM matches WHERE discogs_id=?",
            (str(discogs_id),),
        )
        row = c.fetchone()
        if row is None:
            return None
        return (row["beatport_id"], row["confidence"], row["matcher"])

    def put_match(
        self,
        discogs_id: str,
        beatport_id: str,
        confidence: float,
        matcher: str,
    ) -> None:
        c = self._conn.cursor()
        c.execute(
            """INSERT OR REPLACE INTO matches
               (discogs_id, beatport_id, confidence, matcher, matched_date)
               VALUES (?,?,?,?,?)""",
            (str(discogs_id), str(beatport_id), confidence, matcher, self._today()),
        )
        # Remove any stale nomatch entry so the match is found on future lookups
        c.execute("DELETE FROM nomatches WHERE discogs_id=?", (str(discogs_id),))
        self._conn.commit()

    # ── nomatch cache ──────────────────────────────────────────────────────────

    def is_known_nomatch(self, discogs_id: str) -> bool:
        """Return True if this Discogs ID was recently searched and not found."""
        c = self._conn.cursor()
        c.execute(
            "SELECT checked_date FROM nomatches WHERE discogs_id=?",
            (str(discogs_id),),
        )
        row = c.fetchone()
        if row is None:
            return False
        if self._days_since(row["checked_date"]) > NOMATCH_TTL_DAYS:
            c.execute(
                "DELETE FROM nomatches WHERE discogs_id=?",
                (str(discogs_id),),
            )
            self._conn.commit()
            return False
        return True

    def put_nomatch(self, discogs_id: str) -> None:
        c = self._conn.cursor()
        c.execute(
            "INSERT OR REPLACE INTO nomatches (discogs_id, checked_date) VALUES (?,?)",
            (str(discogs_id), self._today()),
        )
        self._conn.commit()

    def delete_nomatch(self, discogs_id: str) -> None:
        """Remove a nomatch entry (e.g. to force a retry)."""
        c = self._conn.cursor()
        c.execute("DELETE FROM nomatches WHERE discogs_id=?", (str(discogs_id),))
        self._conn.commit()

    # ── BPM verification cache ────────────────────────────────────────────────

    def get_verified_bpm(self, beatport_track_id: str) -> int | None:
        """Return cached verified BPM for a Beatport track, or None.

        Returns None both when the track has not been analyzed and when it was
        analyzed but rejected (low confidence / out of range).  Use
        ``get_verified_bpm_detail()`` to distinguish the two cases.
        """
        c = self._conn.cursor()
        c.execute(
            "SELECT chosen_bpm FROM bpm_verified WHERE beatport_track_id=?",
            (str(beatport_track_id),),
        )
        row = c.fetchone()
        if row is None:
            return None
        return int(row["chosen_bpm"]) if row["chosen_bpm"] is not None else None

    def get_verified_bpm_detail(self, beatport_track_id: str) -> dict | None:
        """Return the full bpm_verified record for a Beatport track, or None.

        Returned dict keys: ``declared_bpm`` (int), ``detected_bpm`` (float),
        ``confidence`` (float), ``chosen_bpm`` (int), ``verified_date`` (str),
        ``cnn_bpm`` and ``cnn_confidence`` (float, None until TempoCNN has
        been consulted).
        """
        c = self._conn.cursor()
        c.execute(
            """SELECT declared_bpm, detected_bpm, confidence, chosen_bpm, verified_date,
                      cnn_bpm, cnn_confidence
               FROM bpm_verified WHERE beatport_track_id=?""",
            (str(beatport_track_id),),
        )
        row = c.fetchone()
        if row is None:
            return None
        return {
            "declared_bpm":  int(row["declared_bpm"]) if row["declared_bpm"] is not None else None,
            "detected_bpm":  float(row["detected_bpm"]),
            "confidence":    float(row["confidence"]),
            "chosen_bpm":    int(row["chosen_bpm"]) if row["chosen_bpm"] is not None else None,
            "verified_date": row["verified_date"],
            "cnn_bpm":        _opt_float(row["cnn_bpm"]),
            "cnn_confidence": _opt_float(row["cnn_confidence"]),
        }

    def put_verified_bpm(
        self,
        beatport_track_id: str,
        sample_url: str,
        declared_bpm: int | None,
        detected_bpm: float,
        confidence: float,
        chosen_bpm: int | None,
        cnn_bpm: float | None = None,
        cnn_confidence: float | None = None,
    ) -> None:
        """Cache a BPM verification result."""
        c = self._conn.cursor()
        c.execute(
            """INSERT OR REPLACE INTO bpm_verified
               (beatport_track_id, sample_url, declared_bpm, detected_bpm,
                confidence, chosen_bpm, verified_date, cnn_bpm, cnn_confidence)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                str(beatport_track_id),
                sample_url,
                declared_bpm,
                detected_bpm,
                confidence,
                chosen_bpm,
                self._today(),
                cnn_bpm,
                cnn_confidence,
            ),
        )
        self._conn.commit()


def _opt_float(value: object) -> float | None:
    return float(value) if value is not None else None  # type: ignore[arg-type]


# ══════════════════════════════════════════════════════════════════════════════
# HTTP client
# ══════════════════════════════════════════════════════════════════════════════

class _BeatportClient:
    """Thin Beatport API v4 HTTP client.

    Authentication is handled externally; pass a valid access token.
    Token refresh is NOT handled here — see BeatportMatcher for that.
    """

    def __init__(self, access_token: str) -> None:
        self._access_token = access_token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": "discogstool/1.0 +https://github.com/andrewboie/discogstool2",
        }

    def _make_url(self, endpoint: str, **params: object) -> str:
        if not endpoint.startswith("/"):
            endpoint = "/" + endpoint
        url = _API_BASE + endpoint
        if params:
            url += "?" + urlencode(params)
        return url

    def _get_raw(self, endpoint: str, **params: object) -> BeatportRelease | BeatportSearchResult | list[BeatportSearchResult] | list[BeatportTrack]:
        url = self._make_url(endpoint, **params)
        try:
            r = requests.get(url, headers=self._headers(), timeout=_HTTP_TIMEOUT)
        except requests.RequestException as e:
            raise BeatportError(f"Network error: {e}") from e
        if not r.ok:
            raise BeatportError(
                f"HTTP {r.status_code} for {endpoint}",
                status_code=r.status_code,
            )
        try:
            data = r.json()
        except ValueError as e:
            raise BeatportError(f"Invalid JSON from {endpoint}: {e}") from e
        # Paginated endpoints wrap results under "results"
        if isinstance(data, dict) and "results" in data:
            return cast(list[BeatportSearchResult], data["results"])
        if isinstance(data, list):
            return cast(list[BeatportSearchResult], data)
        return cast(BeatportRelease, data)

    def search_releases(self, query: str, per_page: int = 5) -> list[BeatportSearchResult]:
        result = self._get_raw("catalog/search", q=query, type="releases", per_page=per_page)
        if isinstance(result, dict):
            releases = result.get("releases", [])
            return cast(list[BeatportSearchResult], releases)
        return cast(list[BeatportSearchResult], result)

    def get_release(self, beatport_id: int | str) -> BeatportRelease:
        result = self._get_raw(f"/catalog/releases/{beatport_id}/")
        if isinstance(result, list):
            raise BeatportError(f"Unexpected list response from releases/{beatport_id}/")
        return cast(BeatportRelease, result)

    def get_release_tracks(self, beatport_id: int | str) -> list[BeatportTrack]:
        result = self._get_raw(
            f"/catalog/releases/{beatport_id}/tracks/",
            per_page=100,
        )
        if isinstance(result, list):
            return cast(list[BeatportTrack], result)
        return []

    def get_track(self, beatport_id: int | str) -> BeatportTrack:
        result = self._get_raw(f"/catalog/tracks/{beatport_id}/")
        if isinstance(result, list):
            raise BeatportError(f"Unexpected list response from tracks/{beatport_id}/")
        return cast(BeatportTrack, result)


class BeatportError(Exception):
    """Raised for all Beatport API errors (network, HTTP, auth, parse failures)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# ══════════════════════════════════════════════════════════════════════════════
# OAuth2 authentication
# ══════════════════════════════════════════════════════════════════════════════

def _fetch_client_id() -> str:
    """Scrape the Beatport API client ID from the docs page JS bundle."""
    try:
        html = requests.get(
            f"{_API_BASE}/docs/", timeout=_HTTP_TIMEOUT
        ).content.decode("utf-8")
    except requests.RequestException as e:
        raise BeatportError(f"Could not fetch docs page: {e}") from e

    for script_url in _SCRIPT_SRC_RE.findall(html):
        full_url = f"https://api.beatport.com{script_url}"
        try:
            js = requests.get(full_url, timeout=_HTTP_TIMEOUT).content.decode("utf-8")
        except requests.RequestException:
            continue
        matches = _CLIENT_ID_RE.findall(js)
        if matches:
            return matches[0]
    raise BeatportError("Could not scrape API_CLIENT_ID from Beatport docs page")


def _authorize(username: str, password: str, client_id: str) -> BeatportAuth:
    """Run the Beatport OAuth2 authorization_code flow.

    Returns a dict with keys: access_token, refresh_token, expires_at.
    """
    redirect_uri = f"{_API_BASE}/auth/o/post-message/"
    try:
        with requests.Session() as s:
            # Step 1: Login with username/password to get session cookies
            r = s.post(
                f"{_API_BASE}/auth/login/",
                json={"username": username, "password": password},
                timeout=_HTTP_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
            if "username" not in data or "email" not in data:
                raise BeatportError(f"Login failed: {data}")

            # Step 2: Get authorization code via OAuth2 redirect
            r = s.get(
                f"{_API_BASE}/auth/o/authorize/",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                },
                allow_redirects=False,
                timeout=_HTTP_TIMEOUT,
            )
            body = r.content.decode("utf-8")
            if "invalid_request" in body:
                paragraphs = _HTML_P_RE.findall(body)
                msg = paragraphs[0] if paragraphs else body
                raise BeatportError(f"OAuth error: {msg}")
            if "Location" not in r.headers:
                raise BeatportError(
                    f"OAuth redirect missing Location header (status={r.status_code})"
                )
            loc_raw = r.headers["Location"]
            # Location may be absolute (https://...) or relative (/path?code=...)
            if loc_raw.startswith("http://") or loc_raw.startswith("https://"):
                location = urlparse(loc_raw)
            else:
                location = urlparse(f"{_API_BASE}{loc_raw}")
            codes = parse_qs(location.query).get("code")
            if not codes:
                raise BeatportError("No authorization code in OAuth redirect")
            auth_code = codes[0]

            # Step 3: Exchange code for tokens
            r = s.post(
                f"{_API_BASE}/auth/o/token/",
                params={
                    "code": auth_code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                },
                timeout=_HTTP_TIMEOUT,
            )
            r.raise_for_status()
            token_data = r.json()
            expires_at = time.time() + int(token_data.get("expires_in", 3600))
            result: BeatportAuth = {
                "access_token": token_data["access_token"],
                "refresh_token": token_data.get("refresh_token", ""),
                "expires_at": expires_at,
            }
            return result
    except requests.HTTPError as e:
        raise BeatportError(
            f"HTTP {e.response.status_code} during authorization"
        ) from e
    except requests.RequestException as e:
        raise BeatportError(f"Network error during authorization: {e}") from e


def _load_auth() -> BeatportAuth | None:
    """Load auth config from disk. Returns None if file missing or malformed."""
    path = auth_file()
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return cast(BeatportAuth, json.load(f))
    except (json.JSONDecodeError, OSError):
        return None


def _save_auth(data: BeatportAuth) -> None:
    path = auth_file()
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(path, 0o600)


def get_client() -> _BeatportClient:
    """Return an authenticated Beatport client, refreshing the token if needed.

    Reads credentials from ~/.discogstool/beatport_auth.json.
    Raises BeatportError if not configured.
    """
    auth = _load_auth()
    if not auth:
        raise BeatportError(
            "Beatport credentials not configured. "
            "Run: python3 beatport.py --setup"
        )

    # Token still valid?
    expires_at: float = auth.get("expires_at", 0.0)
    access_token = auth.get("access_token")
    if time.time() + 30 < expires_at and access_token:
        return _BeatportClient(access_token)

    # Token expired or missing — re-authorize
    username = auth.get("username")
    password = auth.get("password")
    if not username or not password:
        raise BeatportError(
            "Stored token expired and no username/password available. "
            "Run: python3 beatport.py --setup"
        )

    log.debug("Beatport token expired, re-authorizing...")
    client_id = _fetch_client_id()
    token = _authorize(username, password, client_id)
    auth.update(token)
    _save_auth(auth)
    log.debug("Beatport re-authorized successfully")
    new_token = auth.get("access_token", "")
    return _BeatportClient(new_token)


# ══════════════════════════════════════════════════════════════════════════════
# Release matcher abstraction
# ══════════════════════════════════════════════════════════════════════════════

class ReleaseMatcher(ABC):
    """Abstract base class for Discogs→Beatport release matchers.

    Subclasses implement different matching strategies (catalog-number-based,
    LLM-assisted, etc.).  The BeatportMatcher orchestrator tries matchers in
    priority order and uses the first result that meets the confidence
    threshold.
    """

    #: Human-readable name used in cache records and log messages
    name: str = "unknown"

    def _score_candidates(
        self,
        results: list[dict],
        catno: str,
        title: str,
        year: str,
        matcher_name: str,
    ) -> tuple[str | None, float]:
        """Score a list of Beatport search results and return the best match.

        Shared implementation used by CatnoMatcher and TitleMatcher to avoid
        duplicating the year-gate and scoring logic.

        Parameters
        ----------
        results:
            List of Beatport search result dicts (from _BeatportClient.search_releases).
        catno, title, year:
            Discogs release metadata for comparison.
        matcher_name:
            Human-readable name for log messages (e.g. "CatnoMatcher").

        Returns
        -------
        (beatport_id, score) — best matching candidate, or (None, 0.0).
        """
        best_id: str | None = None
        best_score: float = 0.0
        for r in results:
            bp_catno = r.get("catalog_number") or ""
            bp_title = r.get("name") or ""
            bp_year = None
            if r.get("publish_date"):
                try:
                    bp_year = int(str(r["publish_date"])[:4])
                except (ValueError, TypeError):
                    pass

            c_sim = _catno_similarity(catno, bp_catno)
            t_sim = _title_similarity(title, bp_title)

            log.debug(
                "%s: candidate [%s] catno=%r c_sim=%.2f t_sim=%.2f",
                matcher_name, r.get("id"), bp_catno, c_sim, t_sim,
            )

            # Year gate: hard-reject beyond YEAR_HARD_MAX, soft-penalise within it
            year_penalty = 1.0
            if year and bp_year:
                year_diff = abs(int(year) - bp_year)
                if year_diff > YEAR_HARD_MAX:
                    log.debug(
                        "%s: year mismatch discogs=%s beatport=%s, skipping",
                        matcher_name, year, bp_year,
                    )
                    continue
                elif year_diff > 0:
                    year_penalty = YEAR_PENALTY_FACTOR ** year_diff
                    log.debug(
                        "%s: year soft penalty %.2f (diff=%d, discogs=%s beatport=%s)",
                        matcher_name, year_penalty, year_diff, year, bp_year,
                    )

            # Score: catno similarity is primary, title is secondary
            if c_sim >= CATNO_MIN_SCORE:
                score = (c_sim * 0.7 + t_sim * 0.3) * year_penalty
            elif c_sim >= 0.5 and t_sim >= TITLE_MIN_SCORE:
                score = (c_sim * 0.4 + t_sim * 0.6) * year_penalty
            else:
                continue  # not a viable candidate

            if score > best_score:
                best_score = score
                best_id = str(r["id"])
        return best_id, best_score

    @abstractmethod
    def find_release(
        self,
        discogs_release: "DiscogsRelease",
        client: _BeatportClient,
    ) -> tuple[str | None, float]:
        """Search for the Beatport release matching *discogs_release*.

        Returns
        -------
        (beatport_id, confidence)
            *beatport_id* is a string Beatport release ID, or ``None`` if no
            match was found.  *confidence* is a float in [0.0, 1.0].

        Notes
        -----
        Implementations should be conservative — false positives (returning
        the wrong release) are far worse than returning (None, 0.0).
        """


class CatnoMatcher(ReleaseMatcher):
    """Match releases by catalog number, with fuzzy title and year gating.

    Strategy
    --------
    1. Search Beatport for ``<catno> <artist>`` (and fallback to just ``<catno>``).
    2. For each result, compute catalog-number similarity and title similarity.
    3. Gate on:
       - catno similarity ≥ CATNO_MIN_SCORE, OR title similarity ≥ TITLE_MIN_SCORE
         with catno similarity ≥ 0.5 (partial match)
       - year within MAX_YEAR_DIFF (if both have years)
    4. Return the best candidate above threshold, or (None, 0.0).
    """

    name = "catno"

    def find_release(
        self,
        discogs_release: "DiscogsRelease",
        client: _BeatportClient,
    ) -> tuple[str | None, float]:
        catno = discogs_release.getCatno() or ""
        artist = _strip_discogs_artist(discogs_release.getArtist() or "")
        title = discogs_release.getTitle() or ""
        year = discogs_release.getYear()

        if not catno:
            log.debug("CatnoMatcher: no catalog number, skipping")
            return None, 0.0

        queries = [
            f"{catno} {artist}".strip(),  # primary: catno + artist
            catno,                         # fallback: catno alone
        ]

        best_id: str | None = None
        best_score: float = 0.0

        for query in queries:
            try:
                results = client.search_releases(query, per_page=10)
            except BeatportError as e:
                log.debug("CatnoMatcher: search error for %r: %s", query, e)
                continue

            bid, score = self._score_candidates(results, catno, title, year, "CatnoMatcher")
            if score > best_score:
                best_score = score
                best_id = bid

            if best_id:
                break  # don't try fallback query if first worked

        if best_id:
            log.debug(
                "CatnoMatcher: best match beatport_id=%s score=%.3f",
                best_id,
                best_score,
            )
        else:
            log.debug("CatnoMatcher: no match found for catno=%r", catno)

        return best_id, best_score


class TitleMatcher(ReleaseMatcher):
    """Match releases by title + artist, for when catno-based search fails.

    Beatport's search index sometimes doesn't surface a release by catalog
    number (e.g. for newer or smaller labels), but finds it immediately by
    release title.  The same catno + title scoring gates as CatnoMatcher apply
    — we still require a strong catalog-number match on the result, so a
    coincidentally same-titled release on a different label won't be accepted.
    """

    name = "title"

    def find_release(
        self,
        discogs_release: "DiscogsRelease",
        client: _BeatportClient,
    ) -> tuple[str | None, float]:
        title  = discogs_release.getTitle()  or ""
        artist = _strip_discogs_artist(discogs_release.getArtist() or "")
        catno  = discogs_release.getCatno()  or ""
        year   = discogs_release.getYear()

        if not title:
            return None, 0.0

        queries = [
            f"{title} {artist}".strip(),
            title,
        ]

        best_id: str | None = None
        best_score: float   = 0.0

        for query in queries:
            try:
                results = client.search_releases(query, per_page=10)
            except BeatportError as e:
                log.debug("TitleMatcher: search error for %r: %s", query, e)
                continue

            bid, score = self._score_candidates(results, catno, title, year, "TitleMatcher")
            if score > best_score:
                best_score = score
                best_id = bid

            if best_id:
                break

        if best_id:
            log.debug(
                "TitleMatcher: best match beatport_id=%s score=%.3f",
                best_id, best_score,
            )
        else:
            log.debug("TitleMatcher: no match found for title=%r", title)

        return best_id, best_score


class AnthropicMatcher(ReleaseMatcher):
    """Fallback release matcher using the Anthropic API (Claude Haiku).

    When catalog-number and title matchers can't produce a confident result,
    this matcher searches Beatport for candidates (using the same queries),
    presents the top results to Claude Haiku, and asks it to decide whether
    any of them is the same release as the Discogs input.

    Because the LLM sees real candidate metadata rather than trying to recall
    Beatport IDs from training data, it can reliably resolve:
    - Catalog-number format variants (BLKRTZ050 vs BLKRTZ050D)
    - 1-2 year publish-date offsets between vinyl and digital
    - Title wording differences between the two databases

    Configuration (in ~/.discogstool/beatport_auth.json)
    ------------------------------------------------------
    ``anthropic_api_key``
        Anthropic API key.  Falls back to the ``ANTHROPIC_API_KEY`` environment
        variable if absent from the auth file.
    ``anthropic_model``
        Model to use.  Defaults to ``claude-haiku-4-5-20251001``.
    """

    name = "anthropic"

    _API_URL = "https://api.anthropic.com/v1/messages"
    _API_VERSION = "2023-06-01"
    _DEFAULT_MODEL = "claude-haiku-4-5-20251001"

    #: Minimum confidence accepted from the model
    MIN_CONFIDENCE: float = 0.80

    #: Number of Beatport candidates to collect and send to the model
    MAX_CANDIDATES: int = 10

    #: Minimum catno or title similarity to include a candidate for the model
    _CANDIDATE_MIN_SIM: float = 0.25

    def __init__(self) -> None:
        auth = _load_auth() or {}
        self._api_key: str | None = util.resolve_anthropic_key()
        self._model: str = auth.get("anthropic_model") or self._DEFAULT_MODEL

    def is_available(self) -> bool:
        return bool(self._api_key)

    def find_release(
        self,
        discogs_release: "DiscogsRelease",
        client: _BeatportClient,
    ) -> tuple[str | None, float]:
        if not self._api_key:
            log.debug("AnthropicMatcher: no API key configured, skipping")
            return None, 0.0

        candidates = self._collect_candidates(discogs_release, client)
        if not candidates:
            log.debug("AnthropicMatcher: no candidates found to evaluate")
            return None, 0.0

        prompt = self._build_prompt(discogs_release, candidates)
        log.debug(
            "AnthropicMatcher: sending %d candidates to %s", len(candidates), self._model
        )

        try:
            response_text = self._call_api(prompt)
        except Exception as e:
            log.warning("AnthropicMatcher: API call failed: %s", e)
            return None, 0.0

        result = self._parse_response(response_text)
        if result is None:
            log.debug("AnthropicMatcher: could not parse model response")
            return None, 0.0

        beatport_id, confidence = result
        if beatport_id is None:
            log.debug("AnthropicMatcher: model found no match")
            return None, 0.0
        if confidence < self.MIN_CONFIDENCE:
            log.debug(
                "AnthropicMatcher: confidence %.2f below threshold %.2f",
                confidence, self.MIN_CONFIDENCE,
            )
            return None, 0.0

        # Verify the returned ID is one we actually presented
        valid_ids = {str(c["id"]) for c in candidates}
        if str(beatport_id) not in valid_ids:
            log.warning(
                "AnthropicMatcher: model returned ID %s not in candidate list, ignoring",
                beatport_id,
            )
            return None, 0.0

        log.debug(
            "AnthropicMatcher: beatport_id=%s confidence=%.2f", beatport_id, confidence
        )
        return str(beatport_id), confidence

    # ── Internals ──────────────────────────────────────────────────────────────

    def _collect_candidates(
        self,
        discogs_release: "DiscogsRelease",
        client: _BeatportClient,
    ) -> list[dict]:
        """Search Beatport and return up to MAX_CANDIDATES plausible results.

        Uses the same query strategies as CatnoMatcher and TitleMatcher but
        with a lower similarity threshold and no year gating, since the model
        will judge fitness.
        """
        catno  = discogs_release.getCatno()  or ""
        artist = _strip_discogs_artist(discogs_release.getArtist() or "")
        title  = discogs_release.getTitle()  or ""

        queries = list(dict.fromkeys(filter(None, [
            f"{catno} {artist}".strip() if catno else None,
            catno or None,
            f"{title} {artist}".strip() if title else None,
            title or None,
        ])))

        seen: dict[str, dict] = {}
        for query in queries:
            if len(seen) >= self.MAX_CANDIDATES:
                break
            try:
                results = client.search_releases(query, per_page=10)
            except BeatportError as e:
                log.debug("AnthropicMatcher: search error for %r: %s", query, e)
                continue

            for r in results:
                rid = str(r.get("id", ""))
                if not rid or rid in seen:
                    continue
                bp_catno = r.get("catalog_number") or ""
                bp_title = r.get("name") or ""
                c_sim = _catno_similarity(catno, bp_catno) if catno else 0.0
                t_sim = _title_similarity(title, bp_title) if title else 0.0
                if max(c_sim, t_sim) < self._CANDIDATE_MIN_SIM:
                    continue
                seen[rid] = {
                    "id": rid,
                    "name": bp_title,
                    "catalog_number": bp_catno,
                    "publish_date": r.get("publish_date") or "",
                    "_c_sim": c_sim,
                    "_t_sim": t_sim,
                }
                if len(seen) >= self.MAX_CANDIDATES:
                    break

        # Sort by descending max(c_sim, t_sim) so best candidates appear first
        return sorted(seen.values(), key=lambda x: max(x["_c_sim"], x["_t_sim"]), reverse=True)

    def _build_prompt(self, discogs_release: "DiscogsRelease", candidates: list[dict]) -> str:
        tracks: list[str] = []
        for i in range(100):
            try:
                t = discogs_release.getTrack(i)
                tracks.append(f"  {t.getPosition()} {t.getTitle()}")
            except Exception:
                break
        track_list = "\n".join(tracks[:20]) or "  (none)"

        candidate_lines = []
        for c in candidates:
            candidate_lines.append(
                f'  id={c["id"]}  catno="{c["catalog_number"]}"'
                f'  title="{c["name"]}"  date="{c["publish_date"]}"'
            )
        candidate_block = "\n".join(candidate_lines)

        return f"""You are a music database assistant helping match a vinyl release from Discogs to its digital equivalent on Beatport.

Discogs release:
  Artist:  {discogs_release.getArtist()}
  Title:   {discogs_release.getTitle()}
  Label:   {discogs_release.getLabel()}
  Catno:   {discogs_release.getCatno()}
  Year:    {discogs_release.getYear()}
  Country: {discogs_release.getCountry()}
  Tracks:
{track_list}

Beatport search candidates:
{candidate_block}

Instructions:
- The Discogs release is typically a vinyl pressing; the Beatport equivalent is the digital release of the same recording.
- Catalog numbers often differ slightly: Beatport may append a "D" suffix (e.g. BLKRTZ050 → BLKRTZ050D) or use a different format suffix (LP vs D). These are the same release.
- Publish dates may differ by 1-3 years between the vinyl (Discogs) and digital (Beatport) editions.
- Match by recognising the same artist, title, and label family — not by requiring identical metadata.
- If multiple candidates look like a match, pick the one with the closest catalog number.
- If NO candidate is the same release, say so.

Respond with ONLY a JSON object — no other text:
{{"beatport_id": "12345678", "confidence": 0.92}}
or if no match:
{{"beatport_id": null, "confidence": 0.0}}

"confidence" must be a float 0.0–1.0. Only set it above 0.80 if you are genuinely confident. False positives are worse than misses."""

    def _call_api(self, prompt: str) -> str:
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": self._API_VERSION,
            "content-type": "application/json",
        }
        payload = {
            "model": self._model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": prompt}],
        }
        r = requests.post(self._API_URL, headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        content = data.get("content", [])
        if content and content[0].get("type") == "text":
            return content[0]["text"]
        return ""

    @staticmethod
    def _parse_response(text: str) -> tuple[str | None, float] | None:
        """Extract (beatport_id, confidence) from the model's JSON response."""
        # Use raw_decode to find the first valid JSON object (handles nested
        # braces correctly, unlike the previous r'\{[^}]+\}' regex).
        decoder = json.JSONDecoder()
        idx = text.find("{")
        if idx == -1:
            log.warning("AnthropicMatcher: no JSON object found in response")
            return None
        try:
            data, _ = decoder.raw_decode(text, idx)
            bid = data.get("beatport_id")
            conf = float(data.get("confidence", 0.0))
            if bid is None:
                return None, 0.0
            return str(bid), conf
        except (json.JSONDecodeError, TypeError, ValueError) as e:
            log.warning("AnthropicMatcher: failed to parse JSON response: %s", e)
            return None


# ══════════════════════════════════════════════════════════════════════════════
# Track BPM resolution
# ══════════════════════════════════════════════════════════════════════════════

def _fetch_full_release(
    beatport_id: str,
    client: _BeatportClient,
    cache: BeatportCache,
) -> BeatportRelease | None:
    """Fetch a Beatport release with its full tracklist, using cache."""
    cached = cache.get_release(beatport_id)
    if cached is not None:
        log.debug("Using cached Beatport release %s", beatport_id)
        return cached

    log.debug("Fetching Beatport release %s", beatport_id)
    try:
        release = client.get_release(beatport_id)
    except BeatportError as e:
        log.warning("Could not fetch Beatport release %s: %s", beatport_id, e)
        return None

    # Fetch track list for this release.
    try:
        track_stubs = client.get_release_tracks(beatport_id)
    except BeatportError as e:
        log.warning("Could not fetch tracks for release %s: %s", beatport_id, e)
        track_stubs = []

    # Beatport track stubs usually include 'bpm'.  Only fetch the full track
    # object when 'bpm' is absent from the stub, to avoid N extra API round
    # trips for the common case.
    full_tracks = []
    for stub in track_stubs:
        if stub is None:
            continue
        tid = stub.get("id")
        if not tid:
            continue
        if stub.get("bpm") is not None:
            full_tracks.append(stub)
            continue
        # bpm not in stub — fetch full track detail
        try:
            full_track = client.get_track(tid)
            full_tracks.append(full_track)
        except BeatportError as e:
            log.debug("Could not fetch full track %s: %s", tid, e)
            full_tracks.append(stub)  # use stub as fallback (bpm will be None)

    release["tracks"] = full_tracks
    cache.put_release(beatport_id, release)
    return release


def _duration_secs(text: str | None) -> float | None:
    """'6:26' or '1:02:03' → seconds; None if blank or unparseable."""
    m = re.fullmatch(r"(?:(\d+):)?(\d+):(\d\d)", (text or "").strip())
    if not m:
        return None
    h, mins, secs = m.groups()
    return int(h or 0) * 3600 + int(mins) * 60 + int(secs)


def _matching_title(track: "DiscogsTrack", duplicated: set[str]) -> tuple[str, bool]:
    """The title a Discogs track is matched by, and whether it is bare "Untitled".

    - The raw title, not getTitle()'s synthesised one: that turns "Untitled"
      into "{release title} {position}", which is ~92% similar to *every*
      Beatport title sharing the release name (r38114823, False LP A).
    - A bare "Untitled" becomes "untitled {position}", which meets Beatport's
      own "Untitled A1" / "A1 Untitled" naming and borrows nothing else.
    - A title used by more than one track on the release gets the track's
      Remix / Edited By credit names appended — the only thing that tells
      "Words, Breaths & Pauses Remix" (Norman Nodge) from the other one
      (Jonsson/Alter) when Beatport names the remixer.
    """
    raw = track.getTitle(synthesise=False) or ""
    if _normalize_title(raw) == "untitled":
        return f"untitled {track.getPosition()}", True
    if raw in duplicated:
        names = [c["name"] for c in track.getTrackCredits()
                 if c["role"].split("[")[0].strip() in ("Remix", "Edited By")]
        if names:
            return f"{raw} {' '.join(names)}", False
    return raw, False


def _match_tracks(
    discogs_release: "DiscogsRelease",
    beatport_tracks: list[BeatportTrack],
) -> dict[int, dict[str, int | None]]:
    """Match Discogs tracks to Beatport tracks, each Beatport track at most once.

    Returns a dict: {discogs_track_index (0-based): {"bpm": int|None,
    "duration_ms": int|None, "sample_url": str|None, "beatport_track_id":
    str|None}} for every matched track with a BPM or duration.  The
    ``sample_url`` and ``beatport_track_id`` keys are transient — consumed by
    ``_verify_bpms()`` and stripped before returning to callers.

    Digital releases on Beatport may order tracks differently and add or drop
    some, so titles decide, not position:

    1. Every Discogs × Beatport pair is scored by title similarity, and pairs
       are taken best-first with **each track on either side used at most
       once**.  Matching each Discogs track independently used to let one
       Beatport track serve several: on r38114823 Beatport's tracks 01–04
       went to A1–A4, B1–B4, C1–C4 *and* D1–D4, so 12 tracks printed another
       track's BPM.  32 vinyl tracks across the collection were affected.
    2. Ties (scores equal to 0.01) go to the closest **duration**, then keep
       **tracklist order** — not position distance, which misleads when one
       side splits a track (r27795390 lists "Immolare" as three tracks).
    3. Bare "Untitled" tracks still unmatched are paired with the leftover
       Beatport tracks in order, but only when the two counts are equal and no
       known durations disagree (``UNTITLED_ORDER_MAX_GAP_S``).  Otherwise
       they stay unmatched: a blank beats a guess.

    CD tracks of a vinyl+CD release (``getCdTrackIndices``) are left out: they
    repeat vinyl titles and could take the vinyl track's match.

    The coverage gate then rejects the whole match if too few tracks matched,
    which catches a wrong Beatport release (r13593859: a one-track single
    matched to a ten-track album).
    """
    bp_list = []
    for bt in beatport_tracks:
        if bt is None:
            continue
        name = bt.get("name") or ""
        mix = bt.get("mix_name") or ""
        # Combine name + mix_name into a single title string
        if mix and mix.lower() not in ("original mix", "original"):
            combined = f"{name} ({mix})"
        else:
            combined = name
        length_ms = bt.get("length_ms")
        bp_list.append({
            "title":     _normalize_title(combined),
            "bpm":       bt.get("bpm"),
            "length_ms": length_ms,
            "secs":      length_ms / 1000 if length_ms else None,
            "sample_url": bt.get("sample_url"),
            "id":        bt.get("id"),
        })

    cd_tracks = discogs_release.getCdTrackIndices()
    discogs_tracks = [(i, discogs_release.getTrack(i))
                      for i in range(discogs_release.getTotalTracks())
                      if i not in cd_tracks]
    raw_titles = [t.getTitle(synthesise=False) for _, t in discogs_tracks]
    duplicated = {t for t in raw_titles if t and raw_titles.count(t) > 1}

    candidates = []   # (discogs index, track, normalised title, is untitled, secs)
    for idx, dt in discogs_tracks:
        title, untitled = _matching_title(dt, duplicated)
        candidates.append((idx, dt, _normalize_title(title), untitled,
                           _duration_secs(dt.getDuration())))

    # 1–2: best pairs first, one-to-one.
    pairs = []
    for d_order, (_idx, _dt, d_title, untitled, d_secs) in enumerate(candidates):
        if not d_title:
            continue
        scores = [_similarity(d_title, bt["title"]) for bt in bp_list]
        # A bare "Untitled" scores ~0.86 against *any* Beatport "Untitled N"
        # on the shared word alone.  Only its position token ("a1") can say
        # which, so it matches by title only when one Beatport track clearly
        # scores best; otherwise it is left to step 3 (r21560: one Discogs
        # "Untitled" against two Beatport ones would have been a guess).
        if untitled:
            top = sorted((round(x, 2) for x in scores), reverse=True)
            if len(top) > 1 and top[0] == top[1]:
                continue
        for b_order, bt in enumerate(bp_list):
            score = scores[b_order]
            if score < TRACK_MIN_SCORE:
                continue
            gap = abs(d_secs - bt["secs"]) if d_secs and bt["secs"] else float("inf")
            pairs.append((-round(score, 2), gap, d_order, b_order, score))
    pairs.sort()

    assigned: dict[int, tuple[int, float, str]] = {}   # d_order → (b_order, score, how)
    used_bp: set[int] = set()
    for _neg, _gap, d_order, b_order, score in pairs:
        if d_order in assigned or b_order in used_bp:
            continue
        assigned[d_order] = (b_order, score, "title")
        used_bp.add(b_order)

    # 3: leftover bare-"Untitled" tracks, in order, when it is unambiguous.
    left_d = [d for d, c in enumerate(candidates) if c[3] and d not in assigned]
    left_b = [b for b in range(len(bp_list)) if b not in used_bp]
    if left_d and len(left_d) == len(left_b):
        compatible = all(
            not (candidates[d][4] and bp_list[b]["secs"])
            or abs(candidates[d][4] - bp_list[b]["secs"]) <= UNTITLED_ORDER_MAX_GAP_S
            for d, b in zip(left_d, left_b))
        if compatible:
            for d, b in zip(left_d, left_b):
                assigned[d] = (b, 0.0, "untitled, by order")
                used_bp.add(b)

    result: dict[int, dict[str, int | None]] = {}
    for d_order, (b_order, score, how) in sorted(assigned.items()):
        idx, dt = candidates[d_order][0], candidates[d_order][1]
        bt = bp_list[b_order]
        if bt["bpm"] is None and bt["length_ms"] is None:
            log.debug("Track match: [%d] %r → no BPM/duration on Beatport (%s)",
                      idx, dt.getTitle(), how)
            continue
        result[idx] = {
            "bpm":               int(bt["bpm"]) if bt["bpm"] is not None else None,
            "duration_ms":       int(bt["length_ms"]) if bt["length_ms"] is not None else None,
            "sample_url":        bt["sample_url"],
            "beatport_track_id": str(bt["id"]) if bt["id"] is not None else None,
        }
        log.debug("Track match: [%d] %r → Beatport #%d bpm=%s dur_ms=%s (%s, score=%.2f)",
                  idx, dt.getTitle(), b_order, result[idx]["bpm"],
                  result[idx]["duration_ms"], how, score)

    # Coverage gate: reject if too few Discogs tracks matched a Beatport track
    # (BPM or not).  This catches a wrong release match, not missing BPM data.
    if candidates:
        coverage = len(assigned) / len(candidates)
        if coverage < TRACK_COVERAGE_MIN and len(candidates) >= 4:
            log.warning(
                "Track title coverage too low (%.0f%% < %.0f%%), "
                "release match probably wrong — discarding BPM data",
                coverage * 100,
                TRACK_COVERAGE_MIN * 100,
            )
            return {}

    return result


def _accept_detected_bpm(detected: float, confidence: float) -> int | None:
    """Return the Essentia-detected BPM as an integer if it passes quality gates.

    The Essentia-only gate: Beatport's declared BPM is not consulted.  A
    detection is accepted only when it is within ``[BPM_VERIFY_MIN,
    BPM_VERIFY_MAX]`` and its confidence is >= ``BPM_VERIFY_MIN_CONFIDENCE``.
    This is ``_choose_bpm`` with no Beatport figure, so the thresholds live in
    one place; _verify_bpms itself calls ``_choose_bpm``, which adds the
    Beatport-agreement fallback when this gate says no.

    Returns ``None`` if either check fails.
    """
    bpm, why = _choose_bpm(detected, confidence, None)
    log.debug("BPM detect: %.1f BPM: %s", detected, why)
    return bpm


def _bpm_relation(detected: float, declared: int | None) -> str | None:
    """Name the tempo relation between a detection and Beatport's BPM, if any.

    Returns e.g. "is half-time of" when detected ≈ declared × 0.5 within
    ``BPM_AGREE_TOLERANCE``, or None when they don't agree at any of
    ``BPM_AGREE_RATIOS`` (or there is nothing to compare).
    """
    if not declared or declared <= 0 or not detected or detected <= 0:
        return None
    ratio = detected / declared
    for k, name in BPM_AGREE_RATIOS:
        if abs(ratio - k) <= BPM_AGREE_TOLERANCE * k:
            return name
    return None


def _choose_bpm(
    detected: float | None,
    confidence: float | None,
    declared: int | None,
    cnn_bpm: float | None = None,
    cnn_confidence: float | None = None,
) -> tuple[int | None, str]:
    """Decide the BPM to print for one track, and say why.

    The single place this decision is made: _verify_bpms calls it for fresh
    analyses, ``_cached_bpm`` for blank cache hits, and dt_bpm uses both to
    explain its report.

    1. A confident, in-range Essentia detection wins (``_accept_detected_bpm``).
       Beatport is not consulted: in practice these are rarely wrong.
    2. Otherwise, if the detection agrees with Beatport's declared BPM at the
       same tempo or a simple metrical ratio (``BPM_AGREE_RATIOS``), Beatport's
       figure is used — the two independent sources agree on the tempo, and
       Beatport resolves which octave.
    3. Otherwise, a confident in-range TempoCNN reading
       (``TEMPOCNN_MIN_CONFIDENCE``) is used.  TempoCNN is only run when steps
       1–2 leave a blank, so it never changes a BPM those steps would print.
    4. Otherwise there is no BPM: a blank write zone beats a wrong number.

    Returns (bpm or None, human-readable reason).
    """
    if detected is None or confidence is None or (detected == 0.0 and confidence == 0.0):
        why, blank = "analysis failed", "analysis failed → no BPM"
    else:
        in_range = BPM_VERIFY_MIN <= detected <= BPM_VERIFY_MAX
        if in_range and confidence >= BPM_VERIFY_MIN_CONFIDENCE:
            return round(detected), (
                f"confidence {confidence:.2f} ≥ {BPM_VERIFY_MIN_CONFIDENCE:.1f} → accepted")

        why = (f"out of range [{BPM_VERIFY_MIN:.0f}–{BPM_VERIFY_MAX:.0f}]" if not in_range
               else f"confidence {confidence:.2f} < {BPM_VERIFY_MIN_CONFIDENCE:.1f}")
        relation = _bpm_relation(detected, declared)
        if relation:
            return int(declared), f"{why}, but {relation} Beatport's {declared} → {declared}"  # type: ignore[arg-type]
        blank = f"{why} → rejected"

    # Step 3: TempoCNN's second opinion, when it has been consulted.
    if cnn_bpm is None or cnn_confidence is None or (cnn_bpm == 0.0 and cnn_confidence == 0.0):
        return None, blank
    cnn = f"TempoCNN {cnn_bpm:.0f} at agreement {cnn_confidence:.2f}"
    if not BPM_VERIFY_MIN <= cnn_bpm <= BPM_VERIFY_MAX:
        return None, f"{why}; {cnn}, out of range → rejected"
    if cnn_confidence >= TEMPOCNN_MIN_CONFIDENCE:
        return round(cnn_bpm), (
            f"{why}; {cnn} ≥ {TEMPOCNN_MIN_CONFIDENCE:.2f} → {round(cnn_bpm)}")
    return None, f"{why}; {cnn} < {TEMPOCNN_MIN_CONFIDENCE:.2f} → rejected"


def _cached_bpm(detail: dict, declared: int | None) -> tuple[int | None, str]:
    """The BPM to print for an already-analysed track, and why.

    A cached result that prints a BPM is kept as stored.  Only blanks are
    re-decided from the cached measurements with ``_choose_bpm``, which is how
    the Beatport-agreement fallback reaches tracks analysed before it existed
    without re-downloading anything.

    Re-deciding everything would also rewrite the 152 rows analysed before the
    May 2026 Essentia-only change, whose stored BPM is Beatport's figure:
    34 would go blank and 19 shift by ~1 BPM.  That changes BPMs that already
    print, so it isn't done implicitly; ``--reverify`` re-analyses on request.

    A blank that TempoCNN has not yet been consulted on stays blank here;
    ``_needs_second_opinion`` says so and the caller runs TempoCNN.
    """
    if detail["chosen_bpm"] is not None:
        return detail["chosen_bpm"], f"{detail['chosen_bpm']} (stored)"
    return _choose_bpm(detail["detected_bpm"], detail["confidence"],
                       declared or detail["declared_bpm"],
                       detail["cnn_bpm"], detail["cnn_confidence"])


def _needs_second_opinion(detail: dict, bpm: int | None) -> bool:
    """True for a cached blank that TempoCNN has never been consulted on.

    Those were analysed before TempoCNN existed (or while its model was
    unavailable).  Re-downloading their preview to run TempoCNN alone is how
    the cache's existing blanks get filled, one release at a time as they print.
    """
    return bpm is None and detail["cnn_bpm"] is None


# ── Analysers ─────────────────────────────────────────────────────────────────

class _Analyzers:
    """Essentia, and TempoCNN when its model is available.

    Both are loaded on first use and at most once per instance, so a fully
    cached release never imports essentia, and a run whose tracks Essentia
    decides on its own never loads the model.
    """

    def __init__(self) -> None:
        self._es: object | None = None
        self._cnn: object | None = None
        self._cnn_loaded = False

    def essentia(self) -> object:
        if self._es is None:
            import essentia.standard as es  # type: ignore[import-untyped]
            self._es = es
        return self._es

    def tempocnn(self) -> object | None:
        """The TempoCNN predictor, or None if it can't be loaded (logged once)."""
        if not self._cnn_loaded:
            self._cnn_loaded = True
            try:
                es = self.essentia()
            except ImportError as e:
                log.warning("TempoCNN unavailable: essentia not importable: %s", e)
                return None
            self._cnn = _load_tempocnn(es)
        return self._cnn


def _load_tempocnn(es: object) -> _TempoCNN | None:
    """Build the TempoCNN predictor, or return None (and say why).

    Every failure degrades to the decision without step 3, which is exactly
    what printed before TempoCNN existed.
    """
    if not hasattr(es, "TensorflowInputTempoCNN"):
        log.warning("TempoCNN unavailable: the installed essentia lacks "
                    "TensorflowInputTempoCNN — no second opinion on blanks")
        return None
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]
    except ImportError as e:
        log.warning("TempoCNN unavailable: onnxruntime not importable: %s", e)
        return None
    try:
        opts = ort.SessionOptions()
        opts.log_severity_level = 3     # errors only: dt_server shows stderr
        session = ort.InferenceSession(TEMPOCNN_MODEL, sess_options=opts,
                                       providers=["CPUExecutionProvider"])
    except Exception as e:
        log.warning("TempoCNN unavailable: loading %s failed: %s", TEMPOCNN_MODEL, e)
        return None
    return _TempoCNN(es, session)


class _TempoCNN:
    """Essentia's TempoCNN algorithm, with the network run by ONNX Runtime.

    Reproduces ``essentia.standard.TempoCNN`` at its defaults (patch hop 128,
    last partial patch discarded, majority vote): Essentia's own
    TensorflowInputTempoCNN mel bands, cut into patches, each standardised
    by its own mean and population standard deviation, then shaped
    (batch, mels, time, 1) for the model.  On 110 Beatport previews it gave
    the same local and global tempi as essentia-tensorflow, probabilities
    within 2e-5; all 70 readings then in the cache came out identical.
    """

    def __init__(self, es: object, session: object) -> None:
        self._es = es
        self._session = session
        self._input = session.get_inputs()[0].name  # type: ignore[attr-defined]

    def __call__(self, audio: object) -> tuple[float, list[float], list[float]]:
        """(global BPM, local BPM per patch, each patch's top probability)."""
        import numpy as np
        es = self._es
        mel = es.TensorflowInputTempoCNN()  # type: ignore[attr-defined]
        frames = es.FrameGenerator(audio, frameSize=_TEMPOCNN_FRAME,  # type: ignore[attr-defined]
                                   hopSize=_TEMPOCNN_HOP)
        bands = np.array([mel(frame) for frame in frames], dtype=np.float32)
        starts = range(0, len(bands) - _TEMPOCNN_PATCH + 1, _TEMPOCNN_PATCH_HOP)
        if not starts:
            raise ValueError(f"audio too short for TempoCNN: {len(bands)} frames, "
                             f"need {_TEMPOCNN_PATCH}")
        x = np.stack([bands[i:i + _TEMPOCNN_PATCH] for i in starts])
        mean = x.mean(axis=(1, 2), keepdims=True)
        std = x.std(axis=(1, 2), keepdims=True)
        std[std == 0] = 1.0             # Essentia's skipConstantSlices
        x = ((x - mean) / std).transpose(0, 2, 1)[..., np.newaxis]
        probs = self._session.run(None, {self._input: x.astype(np.float32)})[0]  # type: ignore[attr-defined]
        local = [float(i) + _TEMPOCNN_BPM_OFFSET for i in probs.argmax(axis=1)]
        return _tempocnn_majority(local), local, [float(p) for p in probs.max(axis=1)]


def _tempocnn_majority(local_bpms: Sequence[float]) -> float:
    """Essentia's majority vote: the most common local tempo; a tie goes to
    the one that appeared first."""
    best, votes = local_bpms[0], 0
    for bpm in dict.fromkeys(local_bpms):
        n = local_bpms.count(bpm)
        if n > votes:
            best, votes = bpm, n
    return best


def _analyze_track(
    sample_url: str,
    bp_track_id: str,
    declared: int | None,
    cache: BeatportCache,
    tools: _Analyzers,
    detail: dict | None = None,
    on_downloaded: Callable[[], None] | None = None,
) -> dict:
    """Download one track's preview, analyse it, decide its BPM, and cache it.

    With ``detail`` (a cached blank, see ``_needs_second_opinion``) Essentia's
    stored measurement is reused and only TempoCNN runs.  Otherwise Essentia
    runs, and TempoCNN only if ``_choose_bpm`` leaves the track blank.

    Failures never raise: a failed download or analysis is cached as 0.0/0.0
    (and so is not retried), and the track is blank.  The exception is a
    second opinion whose download fails: the cached row is left as it was,
    so being offline once doesn't cost the track TempoCNN for good.
    ``on_downloaded`` is called once the download has been attempted, for
    progress reporting.

    Returns the record: ``detected_bpm``, ``confidence``, ``cnn_bpm``,
    ``cnn_confidence``, ``chosen_bpm``, ``decision``.
    """
    try:
        mp3: bytes | None = _download_preview(sample_url)
    except Exception as e:
        log.warning("BPM detect: track %s download failed: %s", bp_track_id, e)
        mp3 = None
    if on_downloaded is not None:
        on_downloaded()

    if detail is not None and mp3 is None:
        bpm, why = _cached_bpm(detail, declared)
        return {**{k: detail[k] for k in ("detected_bpm", "confidence",
                                          "cnn_bpm", "cnn_confidence")},
                "chosen_bpm": bpm, "decision": why + "; TempoCNN retried next time"}

    if detail is not None:
        detected, confidence = detail["detected_bpm"], detail["confidence"]
    else:
        detected, confidence = 0.0, 0.0
        if mp3 is not None:
            # Outside the try: a missing essentia must raise, not be cached as
            # a failed analysis that is never retried.
            es = tools.essentia()
            try:
                detected, confidence = _detect_bpm(mp3, es)
            except Exception as e:
                log.warning("BPM detect: track %s analysis failed: %s", bp_track_id, e)

    cnn_bpm: float | None = None
    cnn_confidence: float | None = None
    chosen, why = _choose_bpm(detected, confidence, declared)
    if chosen is None:
        if mp3 is None:
            cnn_bpm, cnn_confidence = 0.0, 0.0   # nothing to analyse; don't retry
        else:
            cnn = tools.tempocnn()
            if cnn is not None:
                try:
                    cnn_bpm, cnn_confidence = _detect_tempocnn(mp3, tools.essentia(), cnn)
                except Exception as e:
                    log.warning("BPM detect: track %s TempoCNN failed: %s", bp_track_id, e)
                    cnn_bpm, cnn_confidence = 0.0, 0.0
        chosen, why = _choose_bpm(detected, confidence, declared, cnn_bpm, cnn_confidence)

    log.info("BPM detect: track %s %.1f BPM: %s", bp_track_id, detected, why)
    cache.put_verified_bpm(bp_track_id, sample_url, declared, detected, confidence,
                           chosen, cnn_bpm, cnn_confidence)
    return {
        "detected_bpm":   detected,
        "confidence":     confidence,
        "cnn_bpm":        cnn_bpm,
        "cnn_confidence": cnn_confidence,
        "chosen_bpm":     chosen,
        "decision":       why,
    }


def _verify_bpms(
    track_data: dict[int, dict],
    cache: BeatportCache,
    force: bool = False,
    progress: "Callable[[str, int, int], None] | None" = None,
) -> dict[int, dict[str, int | None]]:
    """Determine BPMs from local analysis of Beatport preview audio.

    Downloads each matched track's preview MP3 from Beatport's CDN and runs
    Essentia's RhythmExtractor2013, then TempoCNN if that leaves a blank.
    What gets printed is decided by ``_choose_bpm``.

    Cache hits keep a stored BPM; stored blanks are re-decided by
    ``_cached_bpm``, so the agreement fallback reaches old analyses too.  A
    stored blank TempoCNN hasn't seen is re-downloaded for TempoCNN alone.

    The transient ``sample_url`` and ``beatport_track_id`` keys are consumed
    here and stripped from the returned dict.

    Parameters
    ----------
    track_data:
        Output from ``_match_tracks()`` — includes transient ``sample_url``
        and ``beatport_track_id`` keys alongside ``bpm`` and ``duration_ms``.
    cache:
        BeatportCache instance for reading/writing bpm_verified entries.
    force:
        If True, ignore cached verification results and re-analyze.
    progress:
        Optional callback ``fn(stage, done, total)`` where stage is
        ``"samples"`` (preview download) or ``"bpm"`` (analysis).
        Only tracks that actually need work are counted, so a fully cached
        release reports nothing.
    """
    # Pass 1: consume transient keys, resolve cache hits, and collect the
    # tracks that genuinely need downloading/analysing.  Doing this first
    # gives an accurate total for progress reporting and lets us skip the
    # (slow) essentia import entirely when everything is cached.
    pending: list[tuple[int, str, str, int | None, dict | None]] = []
    second_opinions: list[tuple[int, str, str, int | None, dict | None]] = []

    for idx, entry in track_data.items():
        declared_bpm = entry.get("bpm")   # Beatport's figure, for the agreement check
        sample_url   = entry.pop("sample_url", None)
        bp_track_id  = entry.pop("beatport_track_id", None)

        # Default: no BPM.  Only overwritten by _choose_bpm.
        entry["bpm"] = None

        if sample_url is None or bp_track_id is None:
            log.debug("BPM detect: track [%d] no preview URL — skipping", idx)
            continue

        # Check cache first (get_verified_bpm_detail returns None only when the
        # track has *never* been analyzed, distinguishing it from a cached None).
        if not force:
            detail = cache.get_verified_bpm_detail(bp_track_id)
            if detail is not None:
                bpm, why = _cached_bpm(detail, declared_bpm)
                log.debug("BPM detect: track [%d] cached: %s", idx, why)
                entry["bpm"] = bpm
                if _needs_second_opinion(detail, bpm):
                    second_opinions.append((idx, sample_url, bp_track_id,
                                            declared_bpm or detail["declared_bpm"], detail))
                continue

        pending.append((idx, sample_url, bp_track_id, declared_bpm, None))

    tools = _Analyzers()
    # Re-downloading a cached blank is only worth it if TempoCNN can run.
    if second_opinions and tools.tempocnn() is not None:
        pending += second_opinions

    if not pending:
        return _strip_transient_keys(track_data)

    # Imported before any download, so a missing essentia raises here (and the
    # label prints without BPMs) rather than after fetching every preview.
    tools.essentia()

    total = len(pending)

    def _report(stage: str, done: int) -> None:
        if progress is not None:
            try:
                progress(stage, done, total)
            except Exception:   # progress must never break a print job
                pass

    _report("samples", 0)
    _report("bpm", 0)

    for n, (idx, sample_url, bp_track_id, declared_bpm, detail) in enumerate(pending, 1):
        record = _analyze_track(sample_url, bp_track_id, declared_bpm, cache, tools,
                                detail=detail,
                                on_downloaded=lambda n=n: _report("samples", n))
        track_data[idx]["bpm"] = record["chosen_bpm"]
        _report("bpm", n)

    return _strip_transient_keys(track_data)


def _download_preview(sample_url: str) -> bytes:
    """Fetch a Beatport preview MP3.  Raises on download failure."""
    resp = requests.get(sample_url, timeout=_HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.content


def _load_audio(mp3_bytes: bytes, es: object, **loader_args: object) -> object:
    """Decode preview MP3 bytes to mono audio with Essentia's MonoLoader."""
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=True) as tmp:
        tmp.write(mp3_bytes)
        tmp.flush()
        return es.MonoLoader(filename=tmp.name, **loader_args)()  # type: ignore[attr-defined]


def _detect_bpm(mp3_bytes: bytes, es: object) -> tuple[float, float]:
    """Run Essentia's RhythmExtractor2013 on preview audio; return (bpm, confidence).

    Raises on analysis failure.
    """
    audio = _load_audio(mp3_bytes, es, sampleRate=44100)
    bpm, _ticks, confidence, _estimates, _intervals = (
        es.RhythmExtractor2013(method="multifeature")(audio)  # type: ignore[attr-defined]
    )
    return float(bpm), float(confidence)


def _tempocnn_confidence(global_bpm: float, local_bpms: Sequence[float]) -> float:
    """Fraction of TempoCNN's local estimates within tolerance of its global one."""
    if not local_bpms or global_bpm <= 0:
        return 0.0
    tol = TEMPOCNN_AGREE_TOLERANCE * global_bpm
    return sum(1 for b in local_bpms if abs(b - global_bpm) <= tol) / len(local_bpms)


def _detect_tempocnn(mp3_bytes: bytes, es: object, cnn: object) -> tuple[float, float]:
    """Run TempoCNN on preview audio; return (bpm, confidence).

    The model expects 11025 Hz input; resampleQuality=4 is what Essentia
    recommends for it.  Raises on analysis failure.
    """
    audio = _load_audio(mp3_bytes, es, sampleRate=11025, resampleQuality=4)
    global_bpm, local_bpms, _probs = cnn(audio)  # type: ignore[operator]
    return float(global_bpm), _tempocnn_confidence(float(global_bpm), list(local_bpms))


def _strip_transient_keys(
    track_data: dict[int, dict],
) -> dict[int, dict[str, int | None]]:
    """Remove ``sample_url`` and ``beatport_track_id`` from each entry."""
    for entry in track_data.values():
        entry.pop("sample_url", None)
        entry.pop("beatport_track_id", None)
    return track_data


# ══════════════════════════════════════════════════════════════════════════════
# Main orchestrator
# ══════════════════════════════════════════════════════════════════════════════

class BeatportMatcher:
    """Orchestrates Beatport BPM lookups for Discogs releases.

    Usage
    -----
        matcher = BeatportMatcher()
        bpms = matcher.find_bpms(discogs_release)
        # bpms: {discogs_track_index: {"bpm": int, "duration_ms": int}}

    Matcher cascade
    ---------------
    Matchers are tried in order until one exceeds MIN_RELEASE_CONFIDENCE:

    1. **CatnoMatcher** — searches ``<catno> <artist>`` (and ``<catno>`` alone
       as a fallback).  Scores by catno similarity (weight 0.7) + title
       similarity (weight 0.3).  Fastest and most accurate when the catalog
       number is clean.

    2. **TitleMatcher** — searches ``<title> <artist>`` (and ``<title>``
       alone).  Same scoring gates as CatnoMatcher.  Used when catno-based
       search doesn't surface the release (e.g. new or niche labels).

    3. **AnthropicMatcher** — collects candidates from multiple Beatport
       queries, sends them to Claude Haiku along with the Discogs metadata, and
       asks it to pick the best match.  Only reached when the cheaper matchers
       fail, because it makes an API call with cost and latency.

    Year-difference handling
    ------------------------
    Digital releases often appear on Beatport later than the vinyl Discogs
    date.  A year penalty of ``YEAR_PENALTY_FACTOR ** year_diff`` (0.85 per
    year of difference) is applied to the score.  Candidates beyond
    ``YEAR_HARD_MAX`` years (3) are hard-rejected.

    Cache behaviour
    ---------------
    - Confirmed matches are stored in ``beatport.db`` (``matches`` table)
      permanently.
    - Releases with no match are stored in ``nomatches`` and retried after
      30 days.
    - Beatport release JSON is cached in ``release_cache`` for 90 days.

    False positive protection
    -------------------------
    Even after a confident release match, the track-level coverage gate
    ensures the match makes sense (enough Discogs tracks found on Beatport).
    The AnthropicMatcher also validates the model's returned ID against the
    candidate list to prevent hallucinated IDs.
    """

    #: Minimum confidence from any matcher to accept a release match
    MIN_RELEASE_CONFIDENCE: float = 0.70

    def __init__(
        self,
        matchers: list[ReleaseMatcher] | None = None,
        cache: BeatportCache | None = None,
    ) -> None:
        if matchers is None:
            matchers = [CatnoMatcher(), TitleMatcher(), AnthropicMatcher()]
        self._matchers = matchers
        self._cache = cache or BeatportCache()
        _attach_file_logger()

    def find_bpms(
        self,
        discogs_release: "DiscogsRelease",
        force: bool = False,
        verify: bool = True,
        reverify: bool = False,
        progress: "Callable[[str, int, int], None] | None" = None,
    ) -> dict[int, dict[str, int | None]]:
        """Find BPMs and durations for all tracks in a Discogs release.

        Parameters
        ----------
        discogs_release:
            A DiscogsRelease instance.
        force:
            If True, ignore cached nomatch entries and retry.
        verify:
            If True (default), cross-reference Beatport BPMs against local
            audio analysis of the preview MP3 using Essentia.
        reverify:
            If True, ignore cached BPM verification results and re-analyze.
        progress:
            Optional callback ``fn(stage, done, total)`` reporting preview
            download ("samples") and Essentia analysis ("bpm") progress.

        Returns
        -------
        dict mapping 0-based Discogs track index →
            {"bpm": int|None, "duration_ms": int|None}.
        An empty dict means no match was found or no data is available.
        """
        discogs_id = str(discogs_release.getId())

        log.debug(
            "=== lookup r%s  %s — %s  [%s]  %s ===",
            discogs_id,
            discogs_release.getArtist(),
            discogs_release.getTitle(),
            discogs_release.getCatno(),
            discogs_release.getYear(),
        )

        # We need an authenticated client for both matching and BPM resolution.
        # Get it once here and pass it through to avoid redundant auth file reads.
        try:
            client = get_client()
        except BeatportError as e:
            log.warning("Cannot get Beatport client: %s", e)
            return {}

        # Check cached match first — a real match always wins over a nomatch entry
        cached_match = self._cache.get_match(discogs_id)
        if cached_match:
            beatport_id, confidence, matcher_name = cached_match
            log.debug(
                "Using cached match: discogs=%s → beatport=%s (conf=%.2f, via %s)",
                discogs_id,
                beatport_id,
                confidence,
                matcher_name,
            )
            return self._resolve_bpms(
                discogs_release, beatport_id, client,
                verify=verify, reverify=reverify, progress=progress,
            )

        # Check cached nomatch (no point running matchers again if we recently failed)
        if not force and self._cache.is_known_nomatch(discogs_id):
            log.debug("Discogs release %s is a cached nomatch, skipping", discogs_id)
            return {}

        # Try each matcher in order
        beatport_id: str | None = None
        best_confidence: float = 0.0
        winning_matcher: str = "none"

        for m in self._matchers:
            try:
                bid, confidence = m.find_release(discogs_release, client)
            except Exception as e:
                log.warning("Matcher %s raised: %s", m.name, e)
                continue

            if bid and confidence >= self.MIN_RELEASE_CONFIDENCE:
                if confidence > best_confidence:
                    beatport_id = bid
                    best_confidence = confidence
                    winning_matcher = m.name
                    # Keep trying others for potentially better confidence
            # If first matcher succeeds, we could break early for speed:
            # break

        if beatport_id is None:
            log.info(
                "No Beatport match found for Discogs release %s (%s - %s)",
                discogs_id,
                discogs_release.getArtist(),
                discogs_release.getTitle(),
            )
            self._cache.put_nomatch(discogs_id)
            return {}

        log.info(
            "Matched Discogs %s → Beatport %s (conf=%.2f, via %s)",
            discogs_id,
            beatport_id,
            best_confidence,
            winning_matcher,
        )
        self._cache.put_match(discogs_id, beatport_id, best_confidence, winning_matcher)
        return self._resolve_bpms(
            discogs_release, beatport_id, client,
            verify=verify, reverify=reverify, progress=progress,
        )

    def _resolve_bpms(
        self,
        discogs_release: "DiscogsRelease",
        beatport_id: str,
        client: _BeatportClient | None = None,
        verify: bool = True,
        reverify: bool = False,
        progress: "Callable[[str, int, int], None] | None" = None,
    ) -> dict[int, dict[str, int | None]]:
        """Fetch Beatport tracks, fuzzy-match to Discogs tracks, and verify BPMs."""
        if client is None:
            try:
                client = get_client()
            except BeatportError as e:
                log.warning("Cannot get Beatport client for BPM resolution: %s", e)
                return {}

        release_data = _fetch_full_release(beatport_id, client, self._cache)
        if release_data is None:
            return {}

        beatport_tracks = release_data.get("tracks", [])
        if not beatport_tracks:
            log.debug("No tracks found in Beatport release %s", beatport_id)
            return {}

        result = _match_tracks(discogs_release, beatport_tracks)

        if verify:
            result = _verify_bpms(result, self._cache, force=reverify,
                                  progress=progress)
        else:
            result = _strip_transient_keys(result)

        return result


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def _setup_credentials() -> None:
    """Interactive setup to store Beatport credentials."""
    print("Beatport credential setup")
    print("Credentials are stored in:", auth_file())
    print()

    auth: BeatportAuth = _load_auth() or cast(BeatportAuth, {})
    username = input(f"Beatport username [{auth.get('username', '')}]: ").strip()
    if username:
        auth["username"] = username
    password = input("Beatport password (leave blank to keep existing): ").strip()
    if password:
        auth["password"] = password

    anthropic_key = input(
        "Anthropic API key for AnthropicMatcher fallback "
        f"[{'set' if auth.get('anthropic_api_key') else 'not set'}] "
        "(leave blank to keep existing): "
    ).strip()
    if anthropic_key:
        auth["anthropic_api_key"] = anthropic_key
    anthropic_model = input(
        f"Anthropic model [{auth.get('anthropic_model', AnthropicMatcher._DEFAULT_MODEL)}] "
        "(leave blank to keep default): "
    ).strip()
    if anthropic_model:
        auth["anthropic_model"] = anthropic_model

    # Clear cached token so it gets refreshed
    auth.pop("access_token", None)
    auth.pop("expires_at", None)

    _save_auth(auth)
    print("Saved. Testing connection...")

    try:
        client = get_client()
        results = client.search_releases("test", per_page=1)
        print(f"Connection OK (got {len(results)} result(s))")
    except BeatportError as e:
        print(f"Connection failed: {e}")
        return

    print("Setup complete.")


if __name__ == "__main__":
    import argparse
    import sys

    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)

    parser = argparse.ArgumentParser(
        description="Beatport BPM lookup for Discogs releases"
    )
    parser.add_argument("--setup", action="store_true", help="Set up credentials")
    parser.add_argument(
        "--release",
        metavar="DISCOGS_ID",
        help="Look up BPMs for a Discogs release (requires discogstool env)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore cached nomatch, force re-query",
    )
    parser.add_argument(
        "--clear-match",
        metavar="DISCOGS_ID",
        help="Remove cached match for a Discogs release",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip BPM verification via preview audio analysis",
    )
    parser.add_argument(
        "--reverify",
        action="store_true",
        help="Re-download and re-analyze preview audio (ignores bpm_verified cache)",
    )
    args = parser.parse_args()

    if args.setup:
        _setup_credentials()
        sys.exit(0)

    if args.clear_match:
        cache = BeatportCache()
        cache.delete_nomatch(args.clear_match)
        c = cache._conn.cursor()
        c.execute("DELETE FROM matches WHERE discogs_id=?", (args.clear_match,))
        cache._conn.commit()
        print(f"Cleared cached match for Discogs release {args.clear_match}")
        sys.exit(0)

    if args.release:
        # Import here to avoid circular dependency during module load
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from client_interface import DiscogsRelease, ClientException

        dr = DiscogsRelease(int(args.release))
        matcher = BeatportMatcher()
        bpms = matcher.find_bpms(
            dr, force=args.force,
            verify=not args.no_verify, reverify=args.reverify,
        )
        if bpms:
            print(f"\nBeatport data for Discogs release {args.release}:")
            for i in range(200):
                try:
                    t = dr.getTrack(i)
                    if t is None:
                        break
                    info    = bpms.get(i) or {}
                    bpm_str = str(info["bpm"]) if info.get("bpm") else "-"
                    ms      = info.get("duration_ms")
                    dur_str = f"{ms//1000//60}:{ms//1000%60:02d}" if ms else "-"
                    print(f"  [{i:3d}] {t.getPosition():4s} {t.getTitle():<50s}  bpm={bpm_str}  dur={dur_str}")
                except (IndexError, AttributeError, ClientException):
                    break
        else:
            print(f"No BPMs found for Discogs release {args.release}")
        sys.exit(0)

    parser.print_help()
