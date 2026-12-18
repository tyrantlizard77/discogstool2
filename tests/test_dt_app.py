"""Tests for dt_app, the rumps menu over app_core.

The menu is built without starting dt_server (start=False), and callbacks are
driven directly with rumps.alert and `open` patched, so nothing appears on
screen.  app_core's own logic is covered in test_app_core.py.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

rumps = pytest.importorskip("rumps")

import app_core  # noqa: E402

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dt_app")
_loader = importlib.machinery.SourceFileLoader("dt_app", _PATH)
_spec = importlib.util.spec_from_loader("dt_app", _loader)
dt_app = importlib.util.module_from_spec(_spec)
sys.modules["dt_app"] = dt_app
_loader.exec_module(dt_app)

BUNDLE = "/Applications/DiscogsTool.app"


@pytest.fixture
def agents(tmp_path, monkeypatch):
    monkeypatch.setattr(app_core, "launch_agents_dir", lambda: str(tmp_path / "LaunchAgents"))
    monkeypatch.setattr(app_core, "log_dir", lambda: str(tmp_path / "Logs"))
    return tmp_path


def _app(bundle=BUNDLE):
    return dt_app.DiscogsToolApp(bundle=bundle, start=False)


def _titles(app):
    return [item.title for item in app.menu.values() if hasattr(item, "title")]


class TestMenu:
    def test_items(self, agents):
        titles = _titles(_app())
        for t in ("Settings…", "Start at Login", "Install Command-Line Tools…",
                  "Open Log", "Get the Browser Extension…", "Check for Updates…",
                  "Quit DiscogsTool"):
            assert t in titles

    def test_bundle_only_items_are_disabled_from_a_checkout(self, agents):
        app = _app(bundle=None)
        assert app.menu["Start at Login"].callback is None
        assert app.menu["Install Command-Line Tools…"].callback is None
        assert _app().menu["Start at Login"].callback is not None

    def test_status_lines_show(self, agents):
        app = _app()
        app._show_status({"discogs": {"status": "ok"}, "beatport": {"status": "ok"}})
        assert (app.discogs_item.title, app.beatport_item.title) == \
            ("🟢 Discogs connected", "🟢 Beatport connected")


class TestStartup:
    def test_old_agent_is_offered_for_removal(self, agents):
        (agents / "LaunchAgents").mkdir()
        (agents / "LaunchAgents" / "com.discogstool.server.plist").write_text("x")
        app = _app()
        with patch.object(dt_app.rumps, "alert", return_value=1) as alert, \
             patch.object(app_core, "remove_old_server_agent") as remove, \
             patch.object(app_core, "port_in_use", return_value=False), \
             patch.object(app.server, "start") as start, \
             patch.object(dt_app.threading, "Timer"):
            app._start_server()
        assert "older DiscogsTool server" in alert.call_args[0][0]
        remove.assert_called_once()
        start.assert_called_once()

    def test_waits_for_the_removed_agent_to_free_the_port(self, agents):
        """Seen on the first real install: bootout returned, the old server
        still held 5679 for a moment, and the app gave up for good."""
        (agents / "LaunchAgents").mkdir()
        (agents / "LaunchAgents" / "com.discogstool.server.plist").write_text("x")
        app = _app()
        busy = iter([True, True, False, False])
        with patch.object(dt_app.rumps, "alert", return_value=1), \
             patch.object(app_core, "remove_old_server_agent"), \
             patch.object(app_core, "port_in_use", lambda port: next(busy)), \
             patch.object(dt_app.time, "sleep"), \
             patch.object(app.server, "start") as start, \
             patch.object(dt_app.threading, "Timer"):
            app._start_server()
        start.assert_called_once()
        assert app._problem is None

    def test_starts_once_a_taken_port_frees(self, agents):
        app = _app()
        with patch.object(app_core, "port_in_use", return_value=True), \
             patch.object(app.server, "start") as start:
            app._start_server()
            with patch.object(app.server, "check", return_value="stopped"):
                app._tick(None)
        start.assert_not_called()
        with patch.object(app_core, "port_in_use", return_value=False), \
             patch.object(app.server, "start") as start, \
             patch.object(app.server, "check", return_value="stopped"), \
             patch.object(dt_app.threading, "Timer"):
            app._tick(None)
        start.assert_called_once()
        assert app._problem is None

    def test_a_problem_explains_itself_on_the_second_line(self, agents):
        app = _app()
        with patch.object(app_core, "port_in_use", return_value=True):
            app._start_server()
        assert app.beatport_item.title.strip()

    def test_port_taken_is_reported_not_fought(self, agents):
        app = _app()
        with patch.object(app_core, "port_in_use", return_value=True), \
             patch.object(app.server, "start") as start:
            app._start_server()
        start.assert_not_called()
        assert "in use" in app.discogs_item.title
        with patch.object(dt_app.rumps, "alert") as alert, \
             patch.object(dt_app, "_open") as opened:
            app.open_settings(None)
        opened.assert_not_called()
        assert "isn't running" in alert.call_args[0][0]


class TestActions:
    def test_settings_opens_the_tokened_page(self, agents):
        app = _app()
        with patch.object(dt_app, "_open") as opened:
            app.open_settings(None)
        opened.assert_called_once_with(app.server.settings_url)

    def test_start_at_login_toggles(self, agents):
        app = _app()
        item = app.menu["Start at Login"]
        app.toggle_login(item)
        assert item.state and app_core.start_at_login_enabled()
        app.toggle_login(item)
        assert not item.state and not app_core.start_at_login_enabled()

    def test_cli_falls_back_to_the_users_bin_if_admin_is_declined(self, agents, monkeypatch):
        monkeypatch.setenv("HOME", str(agents))
        app = _app()
        declined = MagicMock(returncode=1)
        with patch.object(dt_app.os, "access", return_value=False), \
             patch.object(dt_app.subprocess, "run", return_value=declined) as run, \
             patch.object(dt_app.rumps, "alert") as alert:
            app.install_cli(None)
        assert run.call_args[0][0][0] == "/usr/bin/osascript"
        link = agents / ".local" / "bin" / "dt_label"
        assert os.readlink(link) == BUNDLE + "/Contents/MacOS/DiscogsTool"
        assert str(agents / ".local" / "bin") in alert.call_args[0][1]

    def test_update_available(self, agents):
        app = _app()
        with patch.object(dt_app.rumps, "alert", return_value=1), \
             patch.object(dt_app, "_open") as opened:
            app._show_update(("9.9.9", "https://github.com/x/releases/tag/v9.9.9"))
        opened.assert_called_once_with("https://github.com/x/releases/tag/v9.9.9")

    def test_worker_results_reach_the_menu_on_the_main_thread(self, agents):
        app = _app()
        app._inbox.put(("status", {"discogs": {"status": "ok"},
                                   "beatport": {"status": "ok"}}))
        with patch.object(app.server, "check", return_value="running"):
            app._tick(None)
        assert app.discogs_item.title == "🟢 Discogs connected"

    def test_crash_loop_is_shown(self, agents):
        app = _app()
        with patch.object(app.server, "check", return_value="failed"):
            app._tick(None)
        assert "keeps stopping" in app.discogs_item.title

    def test_quit_stops_the_server(self, agents):
        app = _app()
        with patch.object(app.server, "stop") as stop, \
             patch.object(dt_app.rumps, "quit_application"):
            app.quit(None)
        stop.assert_called_once()


class TestAbout:
    def test_about_names_the_version_and_licence(self, agents):
        with patch.object(dt_app.rumps, "alert", return_value=0) as alert, \
             patch.object(dt_app, "_open") as opened:
            _app().about(None)
        title, message = alert.call_args[0][:2]
        assert app_core.APP_VERSION in title
        assert "GPL" in message
        opened.assert_not_called()

    def test_about_opens_the_bundled_notices(self, agents):
        with patch.object(dt_app.rumps, "alert", return_value=1), \
             patch.object(dt_app, "_open") as opened:
            _app().about(None)
        opened.assert_called_once_with(
            BUNDLE + "/Contents/Resources/licenses/NOTICES.txt")

    def test_about_from_a_checkout_offers_no_notices(self, agents):
        with patch.object(dt_app.rumps, "alert", return_value=1) as alert, \
             patch.object(dt_app, "_open") as opened:
            _app(bundle=None).about(None)
        assert "cancel" not in alert.call_args.kwargs
        opened.assert_not_called()

    def test_about_is_in_the_menu(self, agents):
        assert "About DiscogsTool…" in _titles(_app())


class TestMenuBarIcon:
    def test_menu_bar_shows_the_template_icon(self, agents):
        app = _app()
        assert app.icon == dt_app.MENUBAR_ICON and os.path.exists(app.icon)
        assert app.template is True
        assert not app.title          # the icon replaces the "DT" text
