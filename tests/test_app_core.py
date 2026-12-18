"""Tests for app_core: the logic behind the DiscogsTool menu-bar app (dt_app).

dt_app is a thin rumps menu; everything that can be decided without AppKit
lives in app_core and is tested here: supervising dt_server, the login item,
command-line tool links, update checks and the old install_server.sh agent.
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import socket
from unittest.mock import MagicMock, patch

import pytest

import app_core


# ─── ServerSupervisor ────────────────────────────────────────────────────────

class _FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def sup(tmp_path):
    procs, calls = [], []

    def popen(cmd, **kw):
        calls.append((cmd, kw))
        procs.append(_FakeProc())
        return procs[-1]

    clock = _Clock()
    s = app_core.ServerSupervisor("/py", "/app/dt_server", 5679,
                                  str(tmp_path / "logs" / "server.log"),
                                  popen=popen, clock=clock)
    s.procs, s.calls, s.clock = procs, calls, clock
    return s


class TestServerSupervisor:
    def test_starts_dt_server_with_its_token(self, sup):
        sup.start()
        cmd, kw = sup.calls[0]
        assert cmd == ["/py", "/app/dt_server", "--port", "5679"]
        assert kw["env"]["DT_SETTINGS_TOKEN"] == sup.token
        assert len(sup.token) >= 32
        assert sup.settings_url == f"http://localhost:5679/settings?token={sup.token}"
        assert kw["cwd"] == "/app"

    def test_each_supervisor_has_its_own_token(self, sup, tmp_path):
        other = app_core.ServerSupervisor("/py", "/app/dt_server", 5679,
                                          str(tmp_path / "x.log"), popen=MagicMock())
        assert other.token != sup.token

    def test_output_goes_to_the_log(self, sup, tmp_path):
        sup.start()
        out = sup.calls[0][1]["stdout"]
        assert out.name == str(tmp_path / "logs" / "server.log")
        assert sup.calls[0][1]["stderr"] == app_core.subprocess.STDOUT

    def test_running_server_is_left_alone(self, sup):
        sup.start()
        assert sup.check() == "running"
        assert len(sup.calls) == 1

    def test_a_crash_is_restarted(self, sup):
        sup.start()
        sup.procs[0].returncode = 1
        assert sup.check() == "restarted"
        assert len(sup.calls) == 2
        assert sup.calls[1][1]["env"]["DT_SETTINGS_TOKEN"] == sup.token

    def test_a_crash_loop_gives_up(self, sup):
        sup.start()
        states = []
        for _ in range(app_core.ServerSupervisor.MAX_RESTARTS + 2):
            sup.procs[-1].returncode = 1
            sup.clock.now += 1
            states.append(sup.check())
        assert states[-1] == "failed"
        assert len(sup.calls) == 1 + app_core.ServerSupervisor.MAX_RESTARTS
        assert sup.check() == "failed"           # stays given up

    def test_occasional_crashes_keep_restarting(self, sup):
        sup.start()
        for _ in range(app_core.ServerSupervisor.MAX_RESTARTS * 3):
            sup.procs[-1].returncode = 1
            sup.clock.now += app_core.ServerSupervisor.RESTART_WINDOW_S + 1
            assert sup.check() == "restarted"

    def test_stop_terminates_and_is_not_restarted(self, sup):
        sup.start()
        sup.stop()
        assert sup.procs[0].terminated
        assert sup.check() == "stopped"
        assert len(sup.calls) == 1

    def test_stop_kills_if_terminate_hangs(self, sup):
        sup.start()
        proc = sup.procs[0]
        proc.terminate = lambda: None                  # ignores SIGTERM

        def wait(timeout=None):
            if proc.returncode is None:
                raise app_core.subprocess.TimeoutExpired("dt_server", timeout)
            return proc.returncode
        proc.wait = wait
        sup.stop()
        assert proc.killed


class TestPortInUse:
    def test_free_and_taken(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        port = s.getsockname()[1]
        try:
            assert app_core.port_in_use(port)
        finally:
            s.close()
        assert not app_core.port_in_use(port)


# ─── The old install_server.sh agent ─────────────────────────────────────────

class TestOldServerAgent:
    def test_detected_by_its_plist(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_core, "launch_agents_dir", lambda: str(tmp_path))
        assert not app_core.old_server_agent_installed()
        (tmp_path / "com.discogstool.server.plist").write_text("x")
        assert app_core.old_server_agent_installed()

    def test_removal_boots_it_out_then_deletes_the_plist(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_core, "launch_agents_dir", lambda: str(tmp_path))
        plist = tmp_path / "com.discogstool.server.plist"
        plist.write_text("x")
        run = MagicMock()
        app_core.remove_old_server_agent(run=run)
        assert run.call_args[0][0] == ["launchctl", "bootout",
                                       f"gui/{os.getuid()}/com.discogstool.server"]
        assert not plist.exists()


# ─── Start at login ──────────────────────────────────────────────────────────

APP = "/Applications/DiscogsTool.app"


class TestStartAtLogin:
    @pytest.fixture(autouse=True)
    def _agents(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_core, "launch_agents_dir", lambda: str(tmp_path / "LaunchAgents"))
        self.dir = tmp_path / "LaunchAgents"

    def test_plist_opens_the_app(self):
        p = app_core.login_agent_plist(APP)
        assert p["Label"] == "com.discogstool.app"
        assert p["ProgramArguments"] == ["/usr/bin/open", "-a", APP]
        assert p["RunAtLoad"] is True
        assert "KeepAlive" not in p          # the app supervises itself

    def test_enable_writes_and_disable_removes(self):
        assert not app_core.start_at_login_enabled()
        app_core.set_start_at_login(True, APP)
        path = self.dir / "com.discogstool.app.plist"
        with open(path, "rb") as f:
            assert plistlib.load(f) == app_core.login_agent_plist(APP)
        assert app_core.start_at_login_enabled()
        app_core.set_start_at_login(False, APP)
        assert not path.exists() and not app_core.start_at_login_enabled()

    def test_disable_when_not_enabled_is_fine(self):
        app_core.set_start_at_login(False, APP)


# ─── Command-line tools ──────────────────────────────────────────────────────

LAUNCHER = APP + "/Contents/MacOS/DiscogsTool"


class TestCliLinks:
    def test_all_tools_are_linked_to_the_launcher(self, tmp_path):
        dest = tmp_path / "bin"
        result = app_core.install_cli_links(str(dest), LAUNCHER)
        assert sorted(result.linked) == sorted(app_core.CLI_TOOLS)
        assert result.conflicts == []
        for tool in app_core.CLI_TOOLS:
            assert os.readlink(dest / tool) == LAUNCHER

    def test_our_own_old_links_are_replaced(self, tmp_path):
        os.symlink("/Volumes/Old/DiscogsTool.app/Contents/MacOS/DiscogsTool",
                   tmp_path / "dt_label")
        result = app_core.install_cli_links(str(tmp_path), LAUNCHER)
        assert "dt_label" in result.linked
        assert os.readlink(tmp_path / "dt_label") == LAUNCHER

    def test_someone_elses_file_is_left_alone(self, tmp_path):
        (tmp_path / "dt_process").write_text("#!/bin/sh\n")
        os.symlink("/Users/me/projects/discogstool2/dt_label", tmp_path / "dt_label")
        result = app_core.install_cli_links(str(tmp_path), LAUNCHER)
        assert sorted(result.conflicts) == [str(tmp_path / "dt_label"),
                                            str(tmp_path / "dt_process")]
        assert (tmp_path / "dt_process").read_text() == "#!/bin/sh\n"
        assert os.readlink(tmp_path / "dt_label") == "/Users/me/projects/discogstool2/dt_label"

    def test_admin_command_quotes_paths(self, tmp_path):
        launcher = "/Applications/Disc's Tool.app/Contents/MacOS/DiscogsTool"
        argv = app_core.admin_link_command("/usr/local/bin", launcher, ["dt_label"])
        assert argv[:2] == ["/usr/bin/osascript", "-e"]
        script = argv[2]
        assert script.startswith('do shell script "') and \
            script.endswith('" with administrator privileges')
        shell = script[len('do shell script "'):-len('" with administrator privileges')]
        shell = shell.replace('\\"', '"').replace("\\\\", "\\")
        import shlex
        assert shlex.split(shell.split("&&")[1]) == \
            ["ln", "-sfn", launcher, "/usr/local/bin/dt_label"]

    def test_path_hint(self, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        assert not app_core.on_path("/usr/local/bin")
        monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
        assert app_core.on_path("/usr/local/bin")


# ─── Updates ─────────────────────────────────────────────────────────────────

class TestUpdates:
    @pytest.mark.parametrize("tag,parsed", [
        ("v1.2.3", (1, 2, 3)), ("1.2", (1, 2, 0)), ("v2.0.0-beta.1", None), ("junk", None),
    ])
    def test_parse_version(self, tag, parsed):
        assert app_core.parse_version(tag) == parsed

    def test_newer_release_is_offered(self):
        latest = {"tag_name": "v1.3.0", "html_url": "https://github.com/x/y/releases/tag/v1.3.0"}
        assert app_core.newer_release("1.2.9", latest) == ("1.3.0", latest["html_url"])

    @pytest.mark.parametrize("tag", ["v1.2.9", "v1.0.0", "v2.0.0-beta.1", "nonsense"])
    def test_same_older_or_unreadable_is_not(self, tag):
        assert app_core.newer_release("1.2.9", {"tag_name": tag, "html_url": "u"}) is None

    def test_drafts_and_prereleases_are_ignored(self):
        for flag in ("draft", "prerelease"):
            assert app_core.newer_release("1.0.0", {"tag_name": "v9.0.0", "html_url": "u",
                                                    flag: True}) is None

    def test_fetch_asks_github_for_the_latest_release(self):
        seen = {}

        def urlopen(req, timeout):
            seen["url"], seen["timeout"] = req.full_url, timeout
            seen["accept"] = req.get_header("Accept")
            return io.BytesIO(json.dumps({"tag_name": "v1.0.0"}).encode())

        assert app_core.fetch_latest_release(urlopen=urlopen) == {"tag_name": "v1.0.0"}
        assert seen["url"] == f"https://api.github.com/repos/{app_core.GITHUB_REPO}/releases/latest"
        assert seen["accept"] == "application/vnd.github+json"
        assert seen["timeout"] <= 15


# ─── Menu status lines ───────────────────────────────────────────────────────

class TestStatusLines:
    def test_connected_and_not(self):
        lines = app_core.status_lines({"discogs": {"status": "ok"},
                                       "beatport": {"status": "error", "message": "401"}})
        assert lines == ["🟢 Discogs connected", "🔴 Beatport: 401"]

    def test_unconfigured_beatport_is_neutral(self):
        """What dt_server's /status really says when nothing is saved; the
        command-line hint in it means nothing to an app user."""
        lines = app_core.status_lines({
            "discogs": {"status": "error", "message": "not authenticated"},
            "beatport": {"status": "error", "message": "Beatport credentials not "
                         "configured. Run: python3 beatport.py --setup"}})
        assert lines == ["🔴 Discogs: not connected", "⚪ Beatport not set up"]

    def test_long_errors_are_shortened(self):
        line = app_core.status_lines({"discogs": {"status": "ok"},
                                      "beatport": {"status": "error", "message": "x" * 200}})[1]
        assert len(line) <= 60 and line.endswith("…")

    def test_server_down(self):
        assert app_core.status_lines(None) == ["🔴 DiscogsTool server isn't running"]


def test_supervisor_tells_dt_server_its_parent(sup):
    sup.start()
    assert sup.calls[0][1]["env"]["DT_PARENT_PID"] == str(os.getpid())


class TestWaitForPort:
    """launchctl bootout returns before the old server lets go of the port,
    so the app must wait for it rather than check once."""

    def test_returns_as_soon_as_the_port_frees(self):
        busy = iter([True, True, False])
        slept = []
        with patch.object(app_core, "port_in_use", lambda port: next(busy)):
            assert app_core.wait_until_port_free(5679, timeout=10,
                                                 sleep=slept.append, clock=lambda: 0)
        assert len(slept) == 2

    def test_gives_up_after_the_timeout(self):
        now = iter(range(100))
        with patch.object(app_core, "port_in_use", lambda port: True):
            assert not app_core.wait_until_port_free(5679, timeout=5, sleep=lambda s: None,
                                                     clock=lambda: next(now))
