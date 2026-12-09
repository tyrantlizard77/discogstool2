"""Pytest configuration for discogstool2 tests.

Adds the parent directory (discogstool2) to sys.path so that ``import beatport``,
``import util``, etc. all resolve correctly regardless of where pytest is invoked.

Also points HOME at a throwaway directory for the whole session, so nothing the
suite does can reach the real ~/.discogstool.
"""

from __future__ import annotations

import atexit
import ipaddress
import os
import pwd
import shutil
import socket
import sys
import tempfile
from typing import Iterator

import pytest


class NetworkBlocked(RuntimeError):
    """A test tried to reach a non-local host (see ``_no_network``).

    Deliberately not an ``OSError``: code that degrades gracefully when the
    network fails would otherwise catch it, and the leaking test stay green.
    """

# ── Isolate the whole session from the real ~/.discogstool ────────────────────
# Done at import, before any test module loads.  util.datadir() resolves "~"
# per call, so this redirects every config, cache and log path the code uses.
# Without it, the first BeatportMatcher() a test built attached a file handler
# to the real ~/.discogstool/beatport.log, and every run appended lines like
# "No Beatport match found for Discogs release 12345 (Test Artist - Test EP)"
# to the log you read to debug real matches.
REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir
TEST_HOME = tempfile.mkdtemp(prefix="discogstool-test-home-")
os.environ["HOME"] = TEST_HOME
atexit.register(shutil.rmtree, TEST_HOME, ignore_errors=True)

# Ensure the package root is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: live network tests requiring real API credentials "
        "(run with: pytest -m integration)",
    )
    config.addinivalue_line(
        "markers",
        "tempocnn_loader: run beatport's real TempoCNN loader instead of the "
        "default stand-in that reports it unavailable",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip integration tests unless -m integration (or similar) is specified."""
    if config.option.markexpr and "integration" in config.option.markexpr:
        return
    skip_integration = pytest.mark.skip(reason="use -m integration to run live tests")
    for item in items:
        if item.get_closest_marker("integration"):
            item.add_marker(skip_integration)


# ── No network ────────────────────────────────────────────────────────────────

_LOCAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def _is_local(host: object) -> bool:
    """True for loopback addresses and names; anything else is the internet."""
    if host is None:                      # getaddrinfo(None, …): a local bind
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    name = host.strip("[]").split("%")[0].lower()
    if name in _LOCAL_NAMES or name.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(name)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_unspecified


# Every blocked attempt in the current test, so it fails even if the app
# caught NetworkBlocked (much of it catches every Exception around downloads).
network_attempts: list[str] = []


@pytest.fixture(autouse=True)
def _no_network(request: pytest.FixtureRequest,
                monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail any test that reaches a non-local host.

    Patches name resolution and ``socket.connect`` rather than ``requests``,
    so every client — requests, urllib, a raw socket, ssl — is covered.
    Lookups are blocked too, so a leak fails before a packet leaves the
    machine.  Tests marked ``integration`` (live APIs, skipped by default)
    are exempt.

    The attempt raises ``NetworkBlocked`` *and* is recorded; a recorded
    attempt fails the test at teardown, in case the code under test swallowed
    the exception.
    """
    if request.node.get_closest_marker("integration"):
        yield
        return
    network_attempts.clear()

    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def check(host: object, what: str) -> None:
        if not _is_local(host):
            attempt = f"{what} {host!r}"
            network_attempts.append(attempt)
            raise NetworkBlocked(
                f"{request.node.nodeid} tried to {attempt}; "
                "the test suite must not reach the network (mock it)")

    def getaddrinfo(host, *args, **kwargs):
        check(host, "resolve")
        return real_getaddrinfo(host, *args, **kwargs)

    def _target(address: object) -> object:
        # AF_INET/AF_INET6 addresses are tuples; AF_UNIX paths are local.
        return address[0] if isinstance(address, tuple) else None

    def connect(self, address):
        check(_target(address), "connect to")
        return real_connect(self, address)

    def connect_ex(self, address):
        check(_target(address), "connect to")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield
    if network_attempts:
        attempts, network_attempts[:] = list(network_attempts), []
        pytest.fail("test reached for the network (the error may have been "
                    "caught by the code under test): " + "; ".join(attempts),
                    pytrace=False)


@pytest.fixture(autouse=True)
def _no_tempocnn_by_default(request: pytest.FixtureRequest,
                            monkeypatch: pytest.MonkeyPatch) -> None:
    """TempoCNN is unavailable unless a test opts in.

    Any BPM test that ends blank would otherwise reach the real loader, which
    downloads a 5 MB model over the network.  Tests of TempoCNN either patch
    ``beatport._load_tempocnn`` with a fake predictor, or are marked
    ``tempocnn_loader`` to exercise the loader itself with ``requests`` mocked.
    """
    if request.node.get_closest_marker("tempocnn_loader"):
        return
    monkeypatch.setattr("beatport._load_tempocnn", lambda es: None)


# ─── Shared release fixtures ──────────────────────────────────────────────────

def _cheap_and_deep_data() -> dict:
    """Discogs r3854655 (Cheap And Deep – Cheap And Deep Rides Again),
    trimmed to the fields label rendering reads.

    Captured verbatim from the API because it exercises every place Discogs
    keeps credits: per-track `extraartists` (the two remixes, which share a
    title and are indistinguishable without them), release credits scoped by
    `tracks` ("A1, B1"), and unscoped release credits — packing/pressing roles
    that must not print, and a Producer credit naming the release's own artist.
    """
    return {
        "title": "Cheap And Deep Rides Again",
        "year": 2012,
        "country": "US",
        "artists": [{"name": "Cheap And Deep Productions", "anv": "Cheap And Deep",
                     "id": 1563065}],
        "labels": [{"name": "Modular Cowboy", "catno": "sand001"}],
        "styles": ["House", "Techno", "Acid"],
        "genres": ["Electronic"],
        "extraartists": [
            {"name": "Maike Verloh", "anv": "", "role": "Artwork, Design",
             "tracks": "", "id": 2922892},
            {"name": "Mark Richardson (3)", "anv": "MJR", "role": "Lacquer Cut By",
             "tracks": "", "id": 471429},
            {"name": "Cheap And Deep Productions", "anv": "Cheap And Deep",
             "role": "Producer", "tracks": "", "id": 1563065},
            {"name": "Jay Patrick Ahern", "anv": "Jay Ahern", "role": "Producer",
             "tracks": "", "id": 446855},
            {"name": "Goran Simonoski", "anv": "",
             "role": "Producer [Additional Production]", "tracks": "A1, B1",
             "id": 851471},
            {"name": "Uta Alder", "anv": "", "role": "Vocals", "tracks": "A1, B1",
             "id": 1563064},
        ],
        "tracklist": [
            {"position": "A1", "type_": "track", "duration": "",
             "title": "Words, Breaths & Pauses Remix",
             "extraartists": [{"name": "Norman Nodge", "anv": "", "role": "Remix",
                               "tracks": "", "id": 845344}]},
            {"position": "B1", "type_": "track", "duration": "",
             "title": "Words, Breaths & Pauses Remix",
             "extraartists": [{"name": "Jonsson/Alter", "anv": "", "role": "Remix",
                               "tracks": "", "id": 2953668}]},
            {"position": "B2", "type_": "track", "duration": "",
             "title": "Beautiful",
             "extraartists": [
                 {"name": "Morgan Packard", "anv": "",
                  "role": "Producer [Additional Production]", "tracks": "",
                  "id": 223854},
                 {"name": "Crissy Liu", "anv": "", "role": "Vocals", "tracks": "",
                  "id": 2911973}]},
        ],
    }


def make_release(data: dict):
    """A real client_interface.DiscogsRelease over *data*, with no API call.

    Mirrors DiscogsRelease.__init__ (which would fetch) so tests exercise the
    genuine accessors — getCredits(), resolveTrackScope() — rather than mocks
    of them.  No master_id, so getLabelYear() never reaches the network.
    """
    import client_interface
    rel = client_interface.DiscogsRelease.__new__(client_interface.DiscogsRelease)
    rel.rid = data.get("id", 3854655)
    rel.data = data
    rel.data["tracklist"] = [t for t in data["tracklist"]
                             if t["type_"] == "track" and t["title"] != ""]
    rel.totaltracks = len(rel.data["tracklist"])
    rel.imgdata = None
    return rel


@pytest.fixture
def cheap_and_deep():
    """r3854655 as a real DiscogsRelease — see _cheap_and_deep_data()."""
    return make_release(_cheap_and_deep_data())
