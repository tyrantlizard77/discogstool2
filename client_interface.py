#!/usr/bin/env python3

from __future__ import annotations

import discogs_client
import discogs_client.exceptions
import util
import os
import pprint
import re
import database
import time
import unicodedata
import urllib.request, urllib.error, urllib.parse
import sys
import multiprocessing
import threading
import hashlib
import io
from typing import NamedTuple, TypedDict, Union, cast
from PIL import Image

discogs_auth = util.userfile("discogs_auth")
useragent = "discogstool/2.0"
consumer_key = "mWCofNBrngwtGCSBOTDe"
consumer_secret = "nBgWYPSMtAonLobnAuZiowpJyUzhbcgW"
cached_instance: discogs_client.Client | None = None

url_headers: dict[str, str] = {
    'User-Agent' : useragent
}

discogs_lock = multiprocessing.Lock()


# ── TypedDicts for Discogs API response structures ─────────────────────────────

class DiscogsArtistRef(TypedDict, total=False):
    name: str
    anv: str
    id: int
    join: str     # how this artist joins the next: "&", ",", "Presents", …


class DiscogsExtraArtistRef(TypedDict, total=False):
    """One entry of an `extraartists` list — a credit rather than a performer.

    `role` may pack several roles ("Artwork, Design") and bracketed qualifiers
    ("Remix [Reshaped]").  On a release-level entry, `tracks` scopes the credit
    to particular tracks; empty means the whole release.
    """
    name: str
    anv: str
    id: int
    role: str
    tracks: str


class DiscogsCredit(TypedDict):
    """One role held by one artist on one track, as resolved by getCredits()."""
    role: str        # a single role, qualifier included: "Producer [Additional]"
    name: str        # as credited on the release (ANV if set), " (2)" kept
    artist_id: int   # 0 when Discogs has no linked artist


class DiscogsLabelRef(TypedDict, total=False):
    name: str
    catno: str


class _DiscogsImageRefRequired(TypedDict):
    uri: str


class DiscogsImageRef(_DiscogsImageRefRequired, total=False):
    type: str
    width: int
    height: int


class _DiscogsTrackDataRequired(TypedDict):
    position: str
    title: str
    type_: str


class DiscogsTrackData(_DiscogsTrackDataRequired, total=False):
    artists: list[DiscogsArtistRef]
    extraartists: list[DiscogsExtraArtistRef]
    duration: str


class _DiscogsReleaseDataRequired(TypedDict):
    tracklist: list[DiscogsTrackData]
    title: str
    artists: list[DiscogsArtistRef]
    labels: list[DiscogsLabelRef]


class DiscogsReleaseData(_DiscogsReleaseDataRequired, total=False):
    year: int
    master_id: int
    images: list[DiscogsImageRef]
    country: str
    styles: list[str]
    genres: list[str]
    extraartists: list[DiscogsExtraArtistRef]


class ClientException(Exception):
    pass


def get_user_auth_tokens() -> tuple[str, str] | tuple[None, None]:
    if os.path.exists(discogs_auth):
        try:
            with open(discogs_auth, "r") as fp:
                token, secret = fp.read().split("|")
        except ValueError:
            # File exists but content is malformed (e.g. missing '|' separator).
            # Delete it so the next run triggers a fresh OAuth flow.
            os.unlink(discogs_auth)
            return None, None
        except OSError:
            # Transient I/O error — don't delete the file, just return no tokens.
            return None, None
        return str(token), str(secret)
    else:
        return None, None


def set_user_auth_tokens(token: str, secret: str) -> None:
    # Private before the tokens are written: a new file is created 0600, and
    # an existing one is narrowed to 0600 (O_CREAT's mode only applies to new
    # files) before it is truncated and rewritten.  Writing first and calling
    # chmod after would leave a window where others could read them.
    fd = os.open(discogs_auth, os.O_WRONLY | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    os.ftruncate(fd, 0)
    with os.fdopen(fd, "w") as fp:
        fp.write("%s|%s" % (token, secret))


class PendingAuthorization(NamedTuple):
    """A Discogs sign-in waiting for its verification code."""
    url: str        # where the user approves access and is shown the code
    token: str      # OAuth request token and secret, needed to finish
    secret: str


def begin_authorization() -> PendingAuthorization:
    """Step 1 of signing in to Discogs: get the link to send the user to.

    Nothing is stored; the caller keeps the returned request token until
    complete_authorization(), possibly across HTTP requests."""
    c = discogs_client.Client(useragent, consumer_key, consumer_secret)
    try:
        token, secret, url = c.get_authorize_url()
    except discogs_client.exceptions.DiscogsAPIError as e:
        raise ClientException(f"Discogs refused to start sign-in: {e}") from e
    return PendingAuthorization(url, token, secret)


def complete_authorization(pending: PendingAuthorization, verifier: str) -> None:
    """Step 2: exchange the verification code for access tokens and save them.

    Works on a fresh client built from the request token, so it needn't run
    in the process, or on the client, that began the sign-in."""
    global cached_instance
    verifier = verifier.strip()
    if not verifier:
        raise ClientException("Enter the verification code Discogs showed you")
    c = discogs_client.Client(useragent, consumer_key, consumer_secret,
                              pending.token, pending.secret)
    try:
        token, secret = c.get_access_token(verifier)
    except discogs_client.exceptions.DiscogsAPIError as e:
        raise ClientException(
            "Discogs rejected the verification code; start sign-in again") from e
    set_user_auth_tokens(token, secret)
    cached_instance = None      # the next get_client_instance() uses the new tokens


def get_client_instance() -> discogs_client.Client:
    global cached_instance
    if cached_instance:
        return cached_instance

    token, secret = get_user_auth_tokens()

    if not token:
        # Command-line sign-in, on top of the same two steps a settings page uses.
        pending = begin_authorization()
        print(pending.url)
        complete_authorization(pending, input("Verification code: "))
        token, secret = get_user_auth_tokens()

    c = discogs_client.Client(useragent, consumer_key, consumer_secret,
                              token, secret)
    cached_instance = c
    return c


# Recursive type alias for arbitrary JSON-like values.  Spelled with Union and
# string forward references because it is evaluated at runtime, and `X | Y`
# between types (or typing.TypeAlias) needs Python 3.10.
JsonValue = Union[str, int, float, bool, None, "dict[str, JsonValue]", "list[JsonValue]"]


def scrub_data(data: JsonValue) -> JsonValue:
    """Recursively strip whitespace from all string values in a JSON-like structure."""
    if isinstance(data, dict):
        return {k: scrub_data(v) for k, v in data.items()}
    if isinstance(data, list):
        return [scrub_data(i) for i in data]
    if isinstance(data, str):
        return data.strip()
    return data


threadlocal = threading.local()


def _normalize_artwork(imgdata: bytes) -> bytes:
    """Return artwork as a CDJ-compatible JPEG, resized to fit within 800×800.

    Pioneer CDJs require embedded artwork to be JPEG format and no larger than
    800×800 pixels.  This normalises whatever Discogs serves (PNG, large JPEG,
    etc.) into a spec-compliant image so tagging always works correctly.

    The on-disk cache retains the original bytes; only the in-memory copy
    returned by getArtwork() is normalised.
    """
    img = Image.open(io.BytesIO(imgdata))
    if img.width > 800 or img.height > 800:
        img.thumbnail((800, 800), Image.LANCZOS)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=90)
    return out.getvalue()


def _text(value: object) -> str:
    """A Discogs field as display text, with "no information" as "".

    The API sends null for fields it has nothing for — `country` is null on
    about 1% of releases — and a key holding null defeats `.get(key, "")`,
    so the old accessors handed None to f-strings and labels read "None".
    """
    return "" if value is None else str(value).strip()


# Cyrillic and Greek letters drawn exactly like Latin ones.  Discogs
# positions occasionally use them: r38873646 lists its C side as "С1", "С2"
# (Cyrillic Es), which no side regex recognised.
_LOOKALIKES = str.maketrans(
    "АВСЕНІЈКМОРЅТХҮаеіјорсѕху" "ΑΒΕΖΗΙΚΜΝΟΡΤΥΧο",
    "ABCEHIJKMOPSTXYaeijopcsxy" "ABEZHIKMNOPTYXo")


def _position(value: object) -> str:
    """A track position in plain Latin letters and digits, as every side and
    position rule expects: fullwidth forms folded (NFKC), lookalike Cyrillic
    and Greek letters mapped.  Letters with no Latin twin are left alone."""
    return unicodedata.normalize("NFKC", _text(value)).translate(_LOOKALIKES)


def _clean_tracklist(tracklist: list) -> list:
    """The playable tracks, without headings and blank entries, each with
    its position cleaned by _position()."""
    tracks = [t for t in tracklist if t["type_"] == "track" and t["title"] != ""]
    for t in tracks:
        if t.get("position") is not None:
            t["position"] = _position(t["position"])
    return tracks


_DISAMBIG_NAME_RE = re.compile(r"\s*\(\d+\)$")


def _artist_credit(artists: list[DiscogsArtistRef]) -> str:
    """An artists list as credited on the record.

    Each name is its ANV if set, minus Discogs' " (2)"-style disambiguation
    suffix (a database artefact, never part of the credit).  Names are joined
    the way Discogs records them, each artist's `join` linking it to the next:
    "A, B & C", "DJ X Presents Project", "A vs. B".  A missing join falls back
    to " / ", the form getArtist() always uses.
    """
    credit = ""
    join = ""
    for artist in artists:
        name = _DISAMBIG_NAME_RE.sub("", _text(artist.get("anv")) or _text(artist.get("name")))
        if not name:
            continue
        if credit:
            credit += ", " if join == "," else f" {join} " if join else " / "
        credit += name
        join = _text(artist.get("join"))
    return credit


def split_roles(role: str) -> list[str]:
    """Split a Discogs role string into its individual roles.

    Discogs packs several roles into one string ("Artwork, Design"), and a
    role's bracketed qualifier can itself contain commas ("Remix [Remixed,
    Reshaped]"), so this splits only on commas outside brackets.
    """
    parts: list[str] = []
    depth = 0
    current = ""
    for ch in role:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += ch
    parts.append(current.strip())
    return [p for p in parts if p]


def _credits_from(entry: DiscogsExtraArtistRef) -> list[DiscogsCredit]:
    """Expand one extraartists entry into one DiscogsCredit per role."""
    name = _text(entry.get("anv")) or _text(entry.get("name"))
    if not name:
        return []
    artist_id = entry.get("id") or 0
    return [{"role": role, "name": name, "artist_id": artist_id}
            for role in split_roles(_text(entry.get("role")))]


# Separators and range syntax seen in the `tracks` field of release credits:
# "A1, B1", "C2 & C3", "A1 to A3", "A to B2" (a bare side as an endpoint).
_SCOPE_SPLIT_RE = re.compile(r"\s*[,&]\s*")
_SCOPE_RANGE_RE = re.compile(r"^(.+?)\s+to\s+(.+)$", re.IGNORECASE)
# "All", "All Music", "All except D1", "All tracks except A1, A2".  The
# exception list may follow other words, so look for "except" anywhere.
_SCOPE_ALL_RE   = re.compile(r"^all\b(?:.*?\bexcept\b\s*(.*))?", re.IGNORECASE)
_SIDE_RE        = re.compile(r"^([A-Za-z]+)")


class DiscogsRelease:
    data: DiscogsReleaseData
    rid: int
    totaltracks: int
    imgdata: bytes | None

    def __getitem__(self, key: str) -> DiscogsTrackData | DiscogsArtistRef | DiscogsLabelRef | DiscogsImageRef | list[DiscogsTrackData] | list[DiscogsArtistRef] | list[DiscogsLabelRef] | list[DiscogsImageRef] | list[str] | str | int:
        return self.data[key]  # type: ignore[literal-required]

    def getData(self, rid: int) -> DiscogsReleaseData:
        db = getattr(threadlocal, "db", None)
        if db is None:
            db = database.DiscogsDatabase()
            threadlocal.db = db

        key = "release-%d" % rid
        raw = db.get(key)
        if raw is not None:
            data = cast(DiscogsReleaseData, raw)
            if "tracklist" in data:
                return data
            else:
                db.delete(key)

        with discogs_lock:
            client = get_client_instance()

            # Even though rate limiting properly, still see transient
            # "Connection Reset By Peer" and "Bad Status Line" errors
            release = None
            for i in range(3):
                try:
                    time.sleep(1.1 + (5 * i))
                    release = client.release(rid)
                    release.refresh()
                    break
                except Exception:
                    continue

            if release is None:
                raise ClientException("release %d couldn't be fetched" % rid)

        data = cast(DiscogsReleaseData, scrub_data(cast(DiscogsReleaseData, release.data)))  # type: ignore[union-attr]
        db.put(key, data)

        return data

    def __init__(self, rid: int) -> None:
        self.rid = rid
        self.data = self.getData(rid)

        # Filter out non-track items in the tracklist like headings
        self.data["tracklist"] = _clean_tracklist(self.data["tracklist"])
        self.totaltracks = len(self.data["tracklist"])
        self.imgdata = None

    def isCompilation(self) -> bool:
        art = self.getTrack(0).getArtist()

        for i in range(1, self.getTotalTracks()):
            if self.getTrack(i).getArtist() != art:
                return True

        return False

    def getId(self) -> int:
        return self.rid

    def getTotalTracks(self) -> int:
        return self.totaltracks

    def getTrack(self, index: int) -> DiscogsTrack:
        return DiscogsTrack(self, index)

    def getMasterYear(self) -> str | None:
        """Return the earliest release year from the master release, or None.

        Discogs master releases carry the year of the first-ever pressing.
        Returns None when this release has no master, the master cannot be
        fetched, or the master has no year set.
        """
        master_id = self.data.get("master_id")
        if not master_id:  # absent, None, or 0 (Discogs uses 0 for "no master")
            return None

        db = getattr(threadlocal, "db", None)
        if db is None:
            db = database.DiscogsDatabase()
            threadlocal.db = db

        key = f"master-{master_id}"
        cached = db.get(key)
        if cached is not None:
            year = cached.get("year")
            return str(year) if year else None

        with discogs_lock:
            client = get_client_instance()
            master = None
            for i in range(3):
                try:
                    time.sleep(1.1 + (5 * i))
                    master = client.master(master_id)
                    master.refresh()
                    break
                except Exception:
                    continue

        if master is None:
            return None

        master_data = cast(dict, scrub_data(master.data))
        db.put(key, master_data)
        year = master_data.get("year")
        return str(year) if year else None

    def getYear(self) -> str:
        """Return the pressing year as a plain string (safe for file tagging).

        Blank when Discogs has no year: null, missing, or 0 — its placeholder
        for "unknown".  "0" used to come back, which tagged files with year
        0000 and made Beatport's year gate (`if year and bp_year`) reject
        every candidate, since "0" is truthy and ~2000 years off.
        """
        year = self.data.get("year")
        return _text(year) if year else ""

    def getLabelYear(self) -> str:
        """Return the year string formatted for sleeve labels.

        Shows the year of this pressing, with the original release year from
        the master appended in parentheses when this is a later repress:
          - First pressing (or no master data): "2004"
          - Repress: "2025 (2004)"  — pressing, then original
          - No pressing year, master known: "2004"

        Pinned by TestGetLabelYear.test_repress_shows_pressing_then_original.
        """
        pressing_year = self.data.get("year") or 0
        master_year = self.getMasterYear()

        if master_year and pressing_year and master_year != str(pressing_year):
            return f"{pressing_year} ({master_year})"
        if pressing_year:
            return str(pressing_year)
        if master_year:
            return master_year
        return ""

    def compileListData(self, listname: str, keys: list[str]) -> str:
        # Discogs can return an empty list — r3060397 has no labels at all —
        # and indexing items[0] used to crash getLabel()/getCatno() outright.
        items = cast(list[dict[str, str]], self.data.get(listname) or [])  # type: ignore[misc]
        # Each item contributes its first non-blank key; items with nothing
        # (null or empty, e.g. a second label with no catno) are skipped
        # rather than joined as "None" or a dangling " / ".
        values = []
        for item in items:
            for key in keys:
                value = _text(item.get(key))
                if value:
                    values.append(value)
                    break
        return " / ".join(values)

    def getArtist(self) -> str:
        return self.compileListData("artists", ["anv", "name"])

    def getArtistCredit(self) -> str:
        """The artist line as credited: Discogs' joins honoured, ANVs used,
        disambiguation removed ("Lucy & Klock", where getArtist() gives
        "Lucy (12) / Klock").  For display; getArtist() keeps the " / " form
        that audio tags, filenames and Beatport searches already rely on."""
        return _artist_credit(self.data.get("artists") or [])

    def getArtistIds(self) -> set[int]:
        """Discogs ids of the release's main artists (unlinked ones omitted)."""
        return {a["id"] for a in self.data.get("artists", []) if a.get("id")}

    def resolveTrackScope(self, spec: str) -> set[int] | None:
        """Map a release credit's `tracks` field to 0-based track indices.

        Returns None for an empty field: the credit applies to the whole
        release.  Otherwise returns the set of covered indices, matching
        getTrack(i).  Understands everything observed across a 1000-release
        collection:

          "A1", "A1, B1", "C2 & C3"   explicit positions
          "A1 to A3"                  inclusive range, in tracklist order
          "A", "B"                    a bare side: every track on it
          "A to B2"                   a side as a range endpoint
          "All Music", "All except D1"

        Tokens that match no position are ignored rather than guessed at —
        "C3 outro" contributes nothing, so a credit is never attached to a
        track it can't be tied to.
        """
        spec = (spec or "").strip()
        if not spec:
            return None

        positions = [_text(t.get("position")).upper()
                     for t in self.data["tracklist"]]
        everything = set(range(len(positions)))

        m = _SCOPE_ALL_RE.match(spec)
        if m:
            excluded = m.group(1)
            return everything - self._scopeTokens(excluded, positions) if excluded else everything

        return self._scopeTokens(spec, positions)

    @staticmethod
    def _scopeTokens(text: str, positions: list[str]) -> set[int]:
        """Resolve a comma/ampersand separated list of positions, sides and ranges."""

        def side_of(pos: str) -> str:
            m = _SIDE_RE.match(pos)
            return m.group(1) if m else ""

        def on_side(side: str) -> list[int]:
            return [i for i, p in enumerate(positions) if side_of(p) == side]

        def endpoint(tok: str, first: bool) -> int | None:
            tok = tok.strip().upper()
            if tok in positions:
                return positions.index(tok) if first else len(positions) - 1 - positions[::-1].index(tok)
            if tok.isalpha():                     # a bare side, e.g. "A to B2"
                hits = on_side(tok)
                if hits:
                    return hits[0] if first else hits[-1]
            return None

        out: set[int] = set()
        for tok in _SCOPE_SPLIT_RE.split(text.strip()):
            if not tok:
                continue
            rng = _SCOPE_RANGE_RE.match(tok)
            if rng:
                lo = endpoint(rng.group(1), first=True)
                hi = endpoint(rng.group(2), first=False)
                if lo is not None and hi is not None and lo <= hi:
                    out.update(range(lo, hi + 1))
                continue
            up = tok.strip().upper()
            if up in positions:
                out.update(i for i, p in enumerate(positions) if p == up)
            elif up.isalpha():
                out.update(on_side(up))
        return out

    def getLabel(self) -> str:
        return self.compileListData("labels", ["name"])

    def getCatno(self) -> str:
        """Catalogue number(s), " / "-joined; "" when there is none.

        Discogs writes the literal "none" for a release without one
        (r38114823).  Read verbatim it printed "[none]" on labels and sent
        CatnoMatcher searching Beatport for "none".
        """
        values = (_text(label.get("catno")) for label in self.data.get("labels") or [])
        return " / ".join(v for v in values if v and v.lower() != "none")

    def getCountry(self) -> str:
        return _text(self.data.get("country"))

    def getFormats(self) -> list[str]:
        """The release's format names in Discogs order, e.g. ["Box Set", "Vinyl", "CD"].

        One entry per format line, not per item: 3×12" plus a CD is
        ["Vinyl", "CD"], with the counts in each format's `qty`.
        """
        names = (_text(f.get("name")) for f in self.data.get("formats") or [])
        return [n for n in names if n]

    def getCdTrackIndices(self) -> set[int]:
        """Indices of the CD tracks on a vinyl+CD release.

        Discogs doesn't say which medium a track is on, so this goes by
        position.  On a release whose formats include both Vinyl and CD, a
        track is on the CD if its position has no side letter ("1", "12") or
        starts with "CD" ("CD1", "CD-1", "CD1-1") — the three styles across
        every vinyl+CD release in a ~1,170-release collection.

        Labels leave these tracks off, and Beatport track matching ignores
        them: a CD track usually repeats a vinyl title ("1 New Tropics" next to
        F1 "New Tropics") and could otherwise take the vinyl track's match.

        Nothing is returned unless the release has both formats, so vinyl-only
        and CD-only releases are untouched.  If every track would qualify,
        nothing is returned either: that means the rule misread the
        tracklist.  CD tracks written with vinyl letters ("E1") can't be told
        apart.
        """
        if not {"Vinyl", "CD"} <= set(self.getFormats()):
            return set()
        n = self.getTotalTracks()
        cd = set()
        for i in range(n):
            m = _SIDE_RE.match(self.getTrack(i).getPosition())
            side = m.group(1).upper() if m else ""
            if side in ("", "CD"):
                cd.add(i)
        return cd if len(cd) < n else set()

    def getGenre(self) -> str:
        genres = [_text(g) for g in self.data.get("styles") or []]
        if not any(genres):
            genres = [_text(g) for g in self.data.get("genres") or []]
        return ", ".join(g for g in genres if g)

    def getTitle(self, synthesise: bool = True) -> str:
        rt = _text(self.data.get("title"))
        if not rt.startswith("Untitled") or not synthesise:
            return rt

        return self.getCatno()

    def getArtwork(self) -> bytes | None:
        if self.imgdata:
            return self.imgdata

        images = self.data.get("images", [])
        if not images:
            return None

        uri = images[0]["uri"]
        # MD5 gives a stable, filesystem-safe filename for the cache.
        # hash() is explicitly avoided: it is randomised by PYTHONHASHSEED,
        # so using it would orphan cached files on every interpreter restart.
        hashuri = hashlib.md5(uri.encode()).hexdigest()

        with discogs_lock:
            if os.path.exists(util.userfile(hashuri)):
                with open(util.userfile(hashuri), "rb") as fo:
                    imgdata = fo.read()
            else:
                count = 0
                imgdata = b""
                while (True):
                    time.sleep(1.05)
                    count = count + 1
                    try:
                        req = urllib.request.Request(uri, data=None, headers=url_headers)
                        imgdata = urllib.request.urlopen(req).read()
                        break
                    except urllib.error.HTTPError as err:
                        print("Error fetching cover art")
                        print("URL: ", uri)
                        print(err.code, err.reason)
                        print(err.headers)
                        raise
                    except urllib.error.URLError:
                        if (count < 5):
                            continue
                        else:
                            raise

                with open(util.userfile(hashuri), "wb") as fo:
                    fo.write(imgdata)

        self.imgdata = _normalize_artwork(imgdata)
        return self.imgdata

    def __repr__(self) -> str:
        return "<DiscogsRelease %d>" % self.rid

    def __str__(self) -> str:
        return "%s - %s (%s: %s)" % (self.getArtist(), self.getTitle(),
                self.getLabel(), self.getCatno())


class DiscogsTrack:
    tdata: DiscogsTrackData
    release: DiscogsRelease
    index: int

    def __getitem__(self, key: str) -> str | list[DiscogsArtistRef]:
        return self.tdata[key]  # type: ignore[literal-required]

    # Index is from 0
    def __init__(self, release: DiscogsRelease | int, index: int) -> None:
        if isinstance(release, int):
            self.release = DiscogsRelease(release)
        else:
            self.release = release
        self.index = index
        try:
            self.tdata = self.release.data["tracklist"][index]
        except IndexError:
            raise ClientException("Release %s has no track %d" % (release, index))

    def __repr__(self) -> str:
        return "<DiscogsTrack %d:%d>" % (self.release.rid, self.index)

    def __str__(self) -> str:
        return "%s - %s [%s] - %s: %s" % (self.getArtist(), self.release.getTitle(),
                self.release.getLabel(),
                self.tdata["position"], self.getTitle())

    def getTrackNumber(self) -> int:
        return self.index + 1

    def getArtist(self) -> str:
        artists = self.tdata.get("artists")
        if not artists:
            return self.release.getArtist()

        return " / ".join(n for n in (_text(a.get("name")) for a in artists) if n)

    def getTitle(self, synthesise: bool = True) -> str:
        t = _text(self.tdata.get("title"))
        if not t.startswith("Untitled") or not synthesise:
            return t

        return "%s %s" % (self.release.getTitle(), self.getPosition())

    def getPosition(self) -> str:
        return _text(self.tdata.get("position"))

    def getArtistCredit(self) -> str:
        """This track's artist line as credited; the release's if the track
        has no artists of its own (see DiscogsRelease.getArtistCredit)."""
        artists = self.tdata.get("artists")
        if not artists:
            return self.release.getArtistCredit()
        return _artist_credit(artists)

    def getArtistIds(self) -> set[int]:
        """Discogs ids of this track's performing artists.

        Tracks without their own `artists` inherit the release's, the same
        fallback getArtist() uses.
        """
        artists = self.tdata.get("artists")
        if not artists:
            return self.release.getArtistIds()
        return {a["id"] for a in artists if a.get("id")}

    def getTrackCredits(self) -> list[DiscogsCredit]:
        """Credits recorded on this track itself, one entry per role.

        These are the ones Discogs shows under the track in its tracklist —
        "Remix – Norman Nodge".  Release credits, even ones scoped to this
        track, are not included; see getCredits() for those.
        """
        found: list[DiscogsCredit] = []
        for entry in self.tdata.get("extraartists") or []:
            found.extend(_credits_from(entry))
        return found

    def getCredits(self) -> list[DiscogsCredit]:
        """Every credit that applies to this track, one entry per role.

        Discogs records credits in two places: on the track itself
        (getTrackCredits), and on the release with a `tracks` field saying
        which tracks they cover.  Both are merged here.  Release credits with no
        `tracks` field cover every track, so they are included too.

        Labels print only the track's own credits; this fuller view is kept
        for callers that want what Discogs lists on the release as well.

        Order follows Discogs (track credits first); exact duplicates, which
        occur when both places record the same credit, are dropped.
        """
        found: list[DiscogsCredit] = list(self.getTrackCredits())
        for entry in self.release.data.get("extraartists") or []:
            scope = self.release.resolveTrackScope(entry.get("tracks", ""))
            if scope is None or self.index in scope:
                found.extend(_credits_from(entry))

        seen: set[tuple[str, int | str]] = set()
        unique: list[DiscogsCredit] = []
        for c in found:
            key = (c["role"], c["artist_id"] or c["name"])
            if key not in seen:
                seen.add(key)
                unique.append(c)
        return unique

    def getDuration(self) -> str:
        return _text(self.tdata.get("duration"))

    def getRelease(self) -> DiscogsRelease:
        return self.release


if __name__ == "__main__":
    pp = pprint.PrettyPrinter()
    c = get_client_instance()

    t = DiscogsTrack(int(sys.argv[1]), 0)
    pp.pprint(t.release.data)
    print((repr(t)))
    print(t)
