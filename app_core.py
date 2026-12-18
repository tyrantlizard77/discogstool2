"""Logic behind the DiscogsTool menu-bar app (dt_app), kept free of AppKit.

dt_app is a thin rumps menu over this module, which tests/test_app_core.py
covers: supervising dt_server, the login item, command-line tool links,
update checks, and the LaunchAgent install_server.sh used to install.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import secrets
import shlex
import socket
import subprocess
import time
import urllib.request
from typing import Callable, NamedTuple

APP_NAME = "DiscogsTool"
APP_VERSION = "0.1.0"
GITHUB_REPO = "tyrantlizard77/discogstool2"
RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
# The unlisted Chrome Web Store item doesn't exist yet (docs/chrome-webstore-setup.md);
# until it does, the menu offers only the release page, where the signed
# Firefox .xpi is attached.
CHROME_STORE_URL = ""

DEFAULT_PORT = 5679
LOGIN_AGENT_LABEL = "com.discogstool.app"
OLD_SERVER_LABEL = "com.discogstool.server"        # install_server.sh's agent
CLI_TOOLS = ("dt_label", "dt_process", "dt_collection", "dt_bpm")
LAUNCHER_NAME = "DiscogsTool"                      # Contents/MacOS/<this>


def launch_agents_dir() -> str:
    return os.path.expanduser("~/Library/LaunchAgents")


def log_dir() -> str:
    return os.path.expanduser(f"~/Library/Logs/{APP_NAME}")


# ── dt_server supervision ─────────────────────────────────────────────────────

class ServerSupervisor:
    """Runs dt_server as a child process and restarts it if it dies.

    It gives up after MAX_RESTARTS crashes within RESTART_WINDOW_S, so a
    server that can't start (port taken, broken install) doesn't spin.  The
    settings token is made here and handed over in DT_SETTINGS_TOKEN, so the
    app can open the settings page without reading dt_server's files."""

    MAX_RESTARTS = 5
    RESTART_WINDOW_S = 60.0

    def __init__(self, python: str, script: str, port: int, log_path: str, *,
                 popen: Callable = subprocess.Popen,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.python, self.script, self.port, self.log_path = python, script, port, log_path
        self._popen, self._clock = popen, clock
        self.token = secrets.token_urlsafe(32)
        self._proc = None
        self._crashes: list[float] = []
        self._state = "stopped"

    @property
    def settings_url(self) -> str:
        return f"http://localhost:{self.port}/settings?token={self.token}"

    def start(self) -> None:
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        log = open(self.log_path, "a")
        env = dict(os.environ, DT_SETTINGS_TOKEN=self.token, DT_PARENT_PID=str(os.getpid()))
        self._proc = self._popen(
            [self.python, self.script, "--port", str(self.port)],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            env=env, cwd=os.path.dirname(self.script))
        self._state = "running"

    def check(self) -> str:
        """Call periodically.  Returns running, restarted, failed or stopped."""
        if self._state in ("failed", "stopped"):
            return self._state
        if self._proc is None or self._proc.poll() is None:
            return "running"
        now = self._clock()
        self._crashes = [t for t in self._crashes if now - t < self.RESTART_WINDOW_S]
        if len(self._crashes) >= self.MAX_RESTARTS:
            self._state = "failed"
            return "failed"
        self._crashes.append(now)
        self.start()
        return "restarted"

    def stop(self, timeout: float = 5.0) -> None:
        self._state = "stopped"
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=timeout)


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def wait_until_port_free(port: int, timeout: float = 10.0, *,
                         sleep: Callable[[float], None] = time.sleep,
                         clock: Callable[[], float] = time.monotonic) -> bool:
    """True once nothing listens on `port`, False if it's still taken after
    `timeout` seconds.  `launchctl bootout` returns before the server it
    stops has let go of its port."""
    deadline = clock() + timeout
    while port_in_use(port):
        if clock() >= deadline:
            return False
        sleep(0.25)
    return True


# ── The LaunchAgent install_server.sh used to install ─────────────────────────
# It runs a dt_server from a source checkout on the same port, so the app's
# own dt_server couldn't start beside it.

def _old_agent_plist() -> str:
    return os.path.join(launch_agents_dir(), f"{OLD_SERVER_LABEL}.plist")


def old_server_agent_installed() -> bool:
    return os.path.exists(_old_agent_plist())


def remove_old_server_agent(run: Callable = subprocess.run) -> None:
    run(["launchctl", "bootout", f"gui/{os.getuid()}/{OLD_SERVER_LABEL}"],
        capture_output=True)
    try:
        os.unlink(_old_agent_plist())
    except FileNotFoundError:
        pass


# ── Start at login ────────────────────────────────────────────────────────────

def _login_agent_path() -> str:
    return os.path.join(launch_agents_dir(), f"{LOGIN_AGENT_LABEL}.plist")


def login_agent_plist(app_path: str) -> dict:
    # `open -a` starts it as an app, through Launch Services, rather than
    # running the executable bare.  No KeepAlive: the app supervises dt_server
    # itself, and quitting it should stay quit.
    return {"Label": LOGIN_AGENT_LABEL,
            "ProgramArguments": ["/usr/bin/open", "-a", app_path],
            "RunAtLoad": True}


def start_at_login_enabled() -> bool:
    return os.path.exists(_login_agent_path())


def set_start_at_login(enabled: bool, app_path: str) -> None:
    path = _login_agent_path()
    if enabled:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            plistlib.dump(login_agent_plist(app_path), f)
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# ── Command-line tools ────────────────────────────────────────────────────────
# Each tool is a symlink to the app's launcher, which picks the script from
# the name it was run by.  A link already pointing at some DiscogsTool
# launcher (an older copy of the app) is replaced; anything else is someone
# else's, such as a link into a source checkout, and is left alone.

class LinkResult(NamedTuple):
    linked: list
    conflicts: list


def _is_our_link(path: str) -> bool:
    if not os.path.islink(path):
        return False
    target = os.readlink(path)
    return target.endswith(f".app/Contents/MacOS/{LAUNCHER_NAME}")


def plan_cli_links(dest_dir: str) -> LinkResult:
    """Which tools can be linked in dest_dir, and which names are taken."""
    linked, conflicts = [], []
    for tool in CLI_TOOLS:
        path = os.path.join(dest_dir, tool)
        if os.path.lexists(path) and not _is_our_link(path):
            conflicts.append(path)
        else:
            linked.append(tool)
    return LinkResult(linked, conflicts)


def install_cli_links(dest_dir: str, launcher: str) -> LinkResult:
    """Link the tools into a directory this user can write."""
    plan = plan_cli_links(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    for tool in plan.linked:
        path = os.path.join(dest_dir, tool)
        if os.path.lexists(path):
            os.unlink(path)
        os.symlink(launcher, path)
    return plan


def admin_link_command(dest_dir: str, launcher: str, tools: list) -> list:
    """osascript argv that links `tools` into dest_dir with an admin prompt,
    for /usr/local/bin, which a standard user can't write."""
    steps = [f"mkdir -p {shlex.quote(dest_dir)}"] + [
        f"ln -sfn {shlex.quote(launcher)} {shlex.quote(os.path.join(dest_dir, t))}"
        for t in tools]
    shell = " && ".join(steps)
    applescript = shell.replace("\\", "\\\\").replace('"', '\\"')
    return ["/usr/bin/osascript", "-e",
            f'do shell script "{applescript}" with administrator privileges']


def on_path(directory: str) -> bool:
    return directory in os.environ.get("PATH", "").split(os.pathsep)


# ── Updates ───────────────────────────────────────────────────────────────────

_VERSION = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?$")


def parse_version(tag: str):
    """(major, minor, patch) for a plain release tag; None for anything else,
    pre-releases included."""
    m = _VERSION.match(tag.strip())
    if not m:
        return None
    return tuple(int(g or 0) for g in m.groups())


def newer_release(current: str, latest: dict):
    """(version, page URL) if `latest` is a newer full release, else None."""
    if latest.get("draft") or latest.get("prerelease"):
        return None
    mine, theirs = parse_version(current), parse_version(latest.get("tag_name", ""))
    if mine is None or theirs is None or theirs <= mine:
        return None
    return ".".join(map(str, theirs)), latest.get("html_url", RELEASES_URL)


def fetch_latest_release(urlopen: Callable = urllib.request.urlopen) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    with urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


# ── Menu status lines ─────────────────────────────────────────────────────────

_MAX_LINE = 60


def _line(text: str) -> str:
    return text if len(text) <= _MAX_LINE else text[:_MAX_LINE - 1] + "…"


def status_lines(status) -> list:
    """Menu lines for dt_server's /status, or None when it didn't answer."""
    if status is None:
        return ["🔴 DiscogsTool server isn't running"]
    lines = []
    d = status.get("discogs") or {}
    if d.get("status") == "ok":
        lines.append("🟢 Discogs connected")
    elif d.get("message") == "not authenticated":
        lines.append("🔴 Discogs: not connected")
    else:
        lines.append(_line(f"🔴 Discogs: {d.get('message', 'unavailable')}"))
    b = status.get("beatport") or {}
    if b.get("status") == "ok":
        lines.append("🟢 Beatport connected")
    elif b.get("status") == "unavailable" or "not configured" in b.get("message", ""):
        lines.append("⚪ Beatport not set up")
    else:
        lines.append(_line(f"🔴 Beatport: {b.get('message', 'error')}"))
    return lines
