"""Tests for dt_server — Flask HTTP bridge.

Covers:
  - _split_args: --split / --discs argument fragment builder
  - _bpm_args: --no-bpm argument fragment builder
  - /status endpoint: JSON with ok+version+beatport fields
  - /print endpoint: invalid release ID rejection (400)
  - /print endpoint: valid release ID dispatches to _run_dt_label
  - /print endpoint: hide_bpm flag passed through to subprocess
  - /preview/<filename> endpoint: serves files from PREVIEW_DIR
  - OPTIONS preflight: 204 response
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch, MagicMock

import pytest

# ── Load dt_server as a module (it has no .py extension) ─────────────────────

_DT_SERVER_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dt_server"
)

_loader = importlib.machinery.SourceFileLoader("dt_server", _DT_SERVER_PATH)
_spec   = importlib.util.spec_from_loader("dt_server", _loader)
dt_server = importlib.util.module_from_spec(_spec)
sys.modules["dt_server"] = dt_server
_loader.exec_module(dt_server)

_split_args = dt_server._split_args


def _drain_one():
    """Pop the next queued job off the queue.

    Safe because dt_server only starts its worker thread from main(), so
    nothing competes with the test for queue items.
    """
    return dt_server._job_queue.get_nowait()


@pytest.fixture(autouse=True)
def _isolate_jobs():
    """Reset queue and job registry so tests don't leak state into each other."""
    while True:
        try:
            dt_server._job_queue.get_nowait()
        except Exception:
            break
    dt_server._jobs.clear()
    yield
    while True:
        try:
            dt_server._job_queue.get_nowait()
        except Exception:
            break
    dt_server._jobs.clear()
_bpm_args   = dt_server._bpm_args
app         = dt_server.app

# Configure Flask test mode
app.config["TESTING"] = True


@pytest.fixture
def client():
    return app.test_client()


# ─── _split_args ──────────────────────────────────────────────────────────────

class TestSplitArgs:
    def test_no_split(self):
        assert _split_args(False, None) == []

    def test_split_no_discs(self):
        assert _split_args(True, None) == ["--split"]

    def test_split_with_discs(self):
        result = _split_args(True, [1, 2])
        assert "--split" in result
        assert "--discs" in result
        assert "1" in result
        assert "2" in result

    def test_discs_without_split_ignored(self):
        """--discs should only appear when --split is also requested."""
        result = _split_args(False, [1, 2])
        assert "--discs" not in result

    def test_discs_converted_to_strings(self):
        result = _split_args(True, [3])
        assert "3" in result
        # Should not contain the integer 3 — must be a string
        assert 3 not in result

    def test_single_disc(self):
        result = _split_args(True, [2])
        assert "2" in result
        assert "--discs" in result


# ─── _bpm_args ────────────────────────────────────────────────────────────────

class TestBpmArgs:
    def test_no_bpm_false_returns_empty(self):
        assert _bpm_args(False) == []

    def test_no_bpm_true_returns_flag(self):
        assert _bpm_args(True) == ["--no-bpm"]


# ─── /status endpoint ─────────────────────────────────────────────────────────

class TestStatusEndpoint:
    def test_status_returns_200(self, client):
        response = client.get("/status")
        assert response.status_code == 200

    def test_status_ok_true(self, client):
        data = json.loads(response_data := client.get("/status").data)
        assert data["ok"] is True

    def test_status_has_version(self, client):
        data = json.loads(client.get("/status").data)
        assert "version" in data

    def test_status_has_app_version(self, client):
        """The popup footer shows it beside the extension's own version."""
        import app_core
        data = json.loads(client.get("/status").data)
        assert data["app_version"] == app_core.APP_VERSION

    def test_status_has_beatport(self, client):
        data = json.loads(client.get("/status").data)
        assert "beatport" in data

    def test_status_beatport_is_dict(self, client):
        data = json.loads(client.get("/status").data)
        assert isinstance(data["beatport"], dict)

    def test_status_service_keys(self, client):
        """One dot per service in the popup footer.

        'llm' went with dt_find's local backend, and 'anthropic' with dt_find
        and the Beatport Claude fallback (2026-12-10).
        """
        data = json.loads(client.get("/status").data)
        services = set(data) - {"ok", "version", "app_version"}
        assert services == {"discogs", "beatport"}

    def test_status_content_type_json(self, client):
        response = client.get("/status")
        assert "application/json" in response.content_type


# ─── OPTIONS preflight ────────────────────────────────────────────────────────

class TestPreflight:
    def test_print_options(self, client):
        response = client.options("/print")
        assert response.status_code == 204

    def test_status_options(self, client):
        response = client.options("/status")
        assert response.status_code == 204

    def test_preview_options(self, client):
        response = client.options("/preview")
        assert response.status_code == 204


# ─── /print endpoint ──────────────────────────────────────────────────────────

class TestPrintEndpoint:
    def test_missing_release_id_returns_400(self, client):
        response = client.post("/print",
                               data=json.dumps({}),
                               content_type="application/json")
        assert response.status_code == 400

    def test_non_numeric_release_id_returns_400(self, client):
        response = client.post("/print",
                               data=json.dumps({"release_id": "abc"}),
                               content_type="application/json")
        assert response.status_code == 400

    def test_invalid_release_id_message(self, client):
        response = client.post("/print",
                               data=json.dumps({"release_id": "notanumber"}),
                               content_type="application/json")
        data = json.loads(response.data)
        assert data["ok"] is False
        assert "message" in data

    def test_valid_release_id_is_queued(self, client):
        """A valid release ID is accepted and queued, not run inline."""
        response = client.post("/print",
                               data=json.dumps({"release_id": "12345"}),
                               content_type="application/json")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["ok"] is True
        assert "job_id" in data

    def test_successful_print_returns_ok(self, client):
        response = client.post("/print",
                               data=json.dumps({"release_id": "12345"}),
                               content_type="application/json")
        data = json.loads(response.data)
        assert data["ok"] is True

    def test_queue_depth_reported(self, client):
        first = json.loads(client.post(
            "/print", data=json.dumps({"release_id": "111"}),
            content_type="application/json").data)
        second = json.loads(client.post(
            "/print", data=json.dumps({"release_id": "222"}),
            content_type="application/json").data)
        assert second["queued"] >= first["queued"]

    def test_failure_recorded_on_job(self, client):
        """dt_label failing marks the job errored and keeps the message."""
        job = dt_server._new_job("12345", "print")
        job["args"] = ["--", "12345"]
        with patch.object(dt_server, "_run_dt_label",
                          return_value=(1, "boom")):
            dt_server._execute_job(job)
        assert job["state"] == "error"
        assert "boom" in job["error"]

    def test_failure_does_not_stop_later_jobs(self, client):
        """A failed job must not prevent the next one from running."""
        bad = dt_server._new_job("111", "print"); bad["args"] = ["--", "111"]
        good = dt_server._new_job("222", "print"); good["args"] = ["--", "222"]
        with patch.object(dt_server, "_run_dt_label", return_value=(1, "boom")):
            dt_server._execute_job(bad)
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")):
            dt_server._execute_job(good)
        assert bad["state"] == "error"
        assert good["state"] == "done"

    def test_the_saved_profile_applies(self, client):
        """The profile is dt_label's saved one (Settings).  /print used to
        pass the popup's on every job, which also overwrote the saved one."""
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            r = client.post("/print", json={"release_id": "12345", "profile": "dk22243"})
            assert r.status_code == 200
            dt_server._execute_job(_drain_one())
        assert "--label-profile" not in mock_run.call_args[0][0]

    def test_an_old_extensions_dk1247_still_prints(self, client):
        """Extension 2.3 sends profile=dk1247, which dt_label no longer has."""
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            client.post("/print", json={"release_id": "12345", "profile": "dk1247"})
            dt_server._execute_job(_drain_one())
        assert "dk1247" not in mock_run.call_args[0][0]

    def test_preview_passes_no_profile(self, client):
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            client.post("/print", json={"release_id": "12345", "profile": "dk1247",
                                        "preview": True})
        args = mock_run.call_args[0][0]
        assert "--preview" in args and "--label-profile" not in args

    def test_split_flag_passed(self, client):
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            with dt_server.app.app_context():
                dt_server._queue_print("12345", split=True)
            dt_server._execute_job(_drain_one())
        assert "--split" in mock_run.call_args[0][0]

    def test_no_bpm_flag_not_present_by_default(self, client):
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            with dt_server.app.app_context():
                dt_server._queue_print("12345")
            dt_server._execute_job(_drain_one())
        assert "--no-bpm" not in mock_run.call_args[0][0]

    def test_no_bpm_flag_passed_when_requested(self, client):
        with patch.object(dt_server, "_run_dt_label", return_value=(0, "")) as mock_run:
            with dt_server.app.app_context():
                dt_server._queue_print("12345", no_bpm=True)
            dt_server._execute_job(_drain_one())
        assert "--no-bpm" in mock_run.call_args[0][0]

    def test_hide_bpm_passed_to_dt_label(self, client):
        """hide_bpm=true in the POST payload should add --no-bpm to the job args."""
        client.post("/print",
                    data=json.dumps({"release_id": "12345", "hide_bpm": True}),
                    content_type="application/json")
        job = _drain_one()
        assert "--no-bpm" in job["args"]

    def test_hide_bpm_false_by_default(self, client):
        client.post("/print",
                    data=json.dumps({"release_id": "12345"}),
                    content_type="application/json")
        job = _drain_one()
        assert "--no-bpm" not in job["args"]


# ─── /print preview mode ──────────────────────────────────────────────────────

class TestPreviewMode:
    def test_preview_mode_calls_dt_label_with_preview_flag(self, client, tmp_path):
        # _run_dt_label is mocked to create a fake PNG in PREVIEW_DIR
        # (the function first clears PREVIEW_DIR, then calls dt_label, then globs)
        def fake_run(args, *, job=None):
            import pathlib
            (pathlib.Path(dt_server.PREVIEW_DIR) / "12345_label.png").write_bytes(b"fake")
            return (0, "")

        with patch.object(dt_server, "PREVIEW_DIR", str(tmp_path)), \
             patch.object(dt_server, "_run_dt_label", side_effect=fake_run):
            response = client.post("/print",
                                   data=json.dumps({"release_id": "12345", "preview": True}),
                                   content_type="application/json")

        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["ok"] is True
        assert "preview_urls" in data

    def test_preview_no_bpm_flag_passed(self, client, tmp_path):
        """hide_bpm=true in a preview request should pass --no-bpm to dt_label."""
        def fake_run(args, *, job=None):
            import pathlib
            (pathlib.Path(dt_server.PREVIEW_DIR) / "label.png").write_bytes(b"fake")
            return (0, "")

        with patch.object(dt_server, "PREVIEW_DIR", str(tmp_path)), \
             patch.object(dt_server, "_run_dt_label", side_effect=fake_run) as mock_run:
            client.post("/print",
                        data=json.dumps({"release_id": "12345", "preview": True, "hide_bpm": True}),
                        content_type="application/json")

        args_used = mock_run.call_args[0][0]
        assert "--no-bpm" in args_used

    def test_preview_no_pngs_returns_500(self, client, tmp_path):
        """If dt_label exits 0 but produces no PNG, return 500."""
        # Empty tmp_path — no PNG files
        with patch.object(dt_server, "PREVIEW_DIR", str(tmp_path)), \
             patch.object(dt_server, "_run_dt_label", return_value=(0, "")):
            response = client.post("/print",
                                   data=json.dumps({"release_id": "12345", "preview": True}),
                                   content_type="application/json")

        assert response.status_code == 500


# ─── Progress events and job state ────────────────────────────────────────────

class TestProgressEvents:
    def test_apply_event_sets_stage_state(self):
        job = dt_server._new_job("1", "print")
        dt_server._apply_event(job, {"stage": "lookup", "state": "done",
                                     "title": "Various – Playbook001"})
        assert job["stages"]["lookup"]["state"] == "done"
        assert job["title"] == "Various – Playbook001"

    def test_apply_event_carries_counts(self):
        job = dt_server._new_job("1", "print")
        dt_server._apply_event(job, {"stage": "bpm", "state": "progress",
                                     "done": 2, "total": 4})
        assert job["stages"]["bpm"]["done"] == 2
        assert job["stages"]["bpm"]["total"] == 4

    def test_apply_event_records_error(self):
        job = dt_server._new_job("1", "print")
        dt_server._apply_event(job, {"stage": "render", "state": "error",
                                     "message": "too tall"})
        assert job["error"] == "too tall"

    def test_unknown_stage_ignored(self):
        job = dt_server._new_job("1", "print")
        dt_server._apply_event(job, {"stage": "bogus", "state": "done"})
        assert "bogus" not in job["stages"]

    def test_all_stages_start_pending(self):
        job = dt_server._new_job("1", "print")
        assert all(s["state"] == "pending" for s in job["stages"].values())
        assert list(job["stages"]) == list(dt_server.STAGES)


class TestProgressEndpoint:
    def test_progress_reports_depth(self, client):
        client.post("/print", data=json.dumps({"release_id": "12345"}),
                    content_type="application/json")
        data = json.loads(client.get("/progress").data)
        assert data["ok"] is True
        assert data["depth"] == 1

    def test_progress_lists_queued_job(self, client):
        client.post("/print", data=json.dumps({"release_id": "999"}),
                    content_type="application/json")
        data = json.loads(client.get("/progress").data)
        assert data["queued"][0]["release_id"] == "999"

    def test_progress_hides_internal_args(self, client):
        client.post("/print", data=json.dumps({"release_id": "999"}),
                    content_type="application/json")
        data = json.loads(client.get("/progress").data)
        assert "args" not in data["queued"][0]

    def test_progress_counts_failures(self, client):
        job = dt_server._new_job("1", "print")
        job["args"] = ["--", "1"]
        with patch.object(dt_server, "_run_dt_label", return_value=(1, "boom")):
            dt_server._execute_job(job)
        data = json.loads(client.get("/progress").data)
        assert data["failures"] == 1

    def test_clear_jobs_drops_finished(self, client):
        job = dt_server._new_job("1", "print")
        job["args"] = ["--", "1"]
        with patch.object(dt_server, "_run_dt_label", return_value=(1, "boom")):
            dt_server._execute_job(job)
        client.post("/jobs/clear")
        data = json.loads(client.get("/progress").data)
        assert data["failures"] == 0

    def test_progress_options_preflight(self, client):
        assert client.options("/progress").status_code == 204


# ─── CORS origin allowlist ────────────────────────────────────────────────────

class TestCorsOrigins:
    """Only browser-extension origins may talk to the server.

    dt_server binds to localhost, but any web page the user has open could
    otherwise POST to it, so the allowlist must not widen to http(s) origins.
    """

    def test_firefox_origin_allowed(self, client):
        r = client.get("/status", headers={"Origin": "moz-extension://abc123"})
        assert r.headers.get("Access-Control-Allow-Origin") == "moz-extension://abc123"

    def test_chrome_origin_allowed(self, client):
        r = client.get("/status", headers={"Origin": "chrome-extension://def456"})
        assert r.headers.get("Access-Control-Allow-Origin") == "chrome-extension://def456"

    def test_origin_is_echoed_not_wildcarded(self, client):
        r = client.get("/status", headers={"Origin": "chrome-extension://xyz"})
        assert r.headers.get("Access-Control-Allow-Origin") != "*"

    @pytest.mark.parametrize("origin", [
        "https://www.discogs.com",
        "http://localhost:8080",
        "http://evil.example.com",
        "file://",
        "",
    ])
    def test_non_extension_origins_rejected(self, client, origin):
        r = client.get("/status", headers={"Origin": origin})
        assert "Access-Control-Allow-Origin" not in r.headers

    def test_lookalike_origin_rejected(self):
        """Substring tricks must not pass the prefix check."""
        assert not dt_server._is_extension_origin("https://moz-extension://x")
        assert not dt_server._is_extension_origin("https://evil.com/chrome-extension://")

    def test_preflight_carries_cors_headers(self, client):
        r = client.options("/print", headers={"Origin": "chrome-extension://abc"})
        assert r.status_code == 204
        assert r.headers.get("Access-Control-Allow-Origin") == "chrome-extension://abc"
        assert "POST" in r.headers.get("Access-Control-Allow-Methods", "")


# ─── Host check (DNS rebinding) ──────────────────────────────────────────────
#
# dt_server binds to 127.0.0.1, but a page on evil.example can point its own
# hostname at 127.0.0.1 and then read the responses as same-origin.  Its
# requests still carry `Host: evil.example`, so only local names are served.

class TestHostCheck:
    @pytest.mark.parametrize("base", [
        "http://localhost", "http://localhost:5679", "http://127.0.0.1:5679",
        "http://[::1]:5679",
    ])
    def test_local_names_are_served(self, client, base):
        with patch.object(dt_server, "_check_discogs", return_value={}), \
             patch.object(dt_server, "_check_beatport", return_value={}):
            assert client.get("/status", base_url=base).status_code == 200

    @pytest.mark.parametrize("base", [
        "http://evil.example", "http://evil.example:5679",
        "http://localhost.evil.example:5679", "http://127.0.0.1.nip.io:5679",
    ])
    def test_other_names_are_refused(self, client, base):
        assert client.get("/status", base_url=base).status_code == 403
        assert client.post("/print", base_url=base, json={"release_id": 1}).status_code == 403


# ─── Settings: who may use it ────────────────────────────────────────────────
#
# Any web page can send requests to localhost.  The settings routes change
# credentials and the printer, so every one needs the per-launch token, which
# only the menu app (or whoever started dt_server) knows.

TOKEN = "test-settings-token"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(dt_server, "_settings_token", TOKEN)
    monkeypatch.setattr(dt_server, "_pending_discogs", None)
    return TOKEN


def _auth(**extra):
    return {"X-DT-Settings-Token": TOKEN, **extra}


_SETTINGS_POSTS = [
    "/api/settings/discogs/begin", "/api/settings/discogs/complete",
    "/api/settings/beatport", "/api/settings/printer",
]


class TestSettingsAccess:
    def test_page_needs_the_token(self, client, token):
        assert client.get("/settings").status_code == 403
        assert client.get("/settings?token=wrong").status_code == 403
        r = client.get(f"/settings?token={TOKEN}")
        assert r.status_code == 200 and b"<html" in r.data.lower()

    def test_page_has_no_token_without_a_launch(self, client, monkeypatch):
        """If no token was ever set, nothing matches, not even an empty one."""
        monkeypatch.setattr(dt_server, "_settings_token", "")
        assert client.get("/settings?token=").status_code == 403
        assert client.get("/api/settings", headers={"X-DT-Settings-Token": ""}).status_code == 403

    def test_api_needs_the_token_header(self, client, token):
        assert client.get("/api/settings").status_code == 403
        assert client.get(f"/api/settings?token={TOKEN}").status_code == 403
        assert client.get("/api/settings", headers={"X-DT-Settings-Token": "x"}).status_code == 403

    @pytest.mark.parametrize("path", _SETTINGS_POSTS)
    def test_changes_need_the_token(self, client, token, path):
        with patch("beatport.update_credentials") as save, \
             patch("client_interface.begin_authorization") as begin, \
             patch.object(dt_server, "_save_printer_config") as printer:
            r = client.post(path, json={"username": "u", "password": "p",
                                        "code": "c", "printer": "tcp://h:9100",
                                        "model": "QL-1110NWB", "profile": "dk22205"})
        assert r.status_code == 403
        save.assert_not_called(); begin.assert_not_called(); printer.assert_not_called()

    @pytest.mark.parametrize("origin", [
        "http://evil.example", "https://localhost.evil.example",
        "moz-extension://abc", "chrome-extension://abc", "null",
    ])
    def test_other_origins_are_refused_even_with_the_token(self, client, token, origin):
        r = client.get("/api/settings", headers=_auth(Origin=origin))
        assert r.status_code == 403

    def test_own_origin_is_allowed(self, client, token):
        with patch.object(dt_server, "_settings_state", return_value={}):
            r = client.get("/api/settings", base_url="http://localhost:5679",
                           headers=_auth(Origin="http://localhost:5679"))
        assert r.status_code == 200

    def test_no_cors_headers_for_settings(self, client, token):
        """The extension allowance doesn't reach the settings routes."""
        with patch.object(dt_server, "_settings_state", return_value={}):
            for path in ("/api/settings", f"/settings?token={TOKEN}"):
                r = client.get(path, headers=_auth(Origin="moz-extension://abc"))
                assert "Access-Control-Allow-Origin" not in r.headers

    def test_changes_must_be_json(self, client, token):
        """A plain HTML form can't send JSON, so it can't post here at all."""
        with patch("beatport.update_credentials") as save:
            r = client.post("/api/settings/beatport", headers=_auth(),
                            data={"username": "u", "password": "p"})
        assert r.status_code == 415
        save.assert_not_called()


# ─── Settings: what it does ──────────────────────────────────────────────────

_CHOICES = {"profiles": [{"name": "dk22205", "description": "62mm continuous"},
                         {"name": "dk22243", "description": "continuous"}],
            "default_profile": "dk22243",
            "models": ["QL-700", "QL-1110NWB"], "default_model": "QL-1110NWB"}


@pytest.fixture
def choices(monkeypatch):
    monkeypatch.setattr(dt_server, "_label_choices", lambda: _CHOICES)


class TestSettingsState:
    def test_reports_everything_but_the_password(self, client, token, choices):
        import beatport, client_interface, util
        beatport.update_credentials("dj", "hunter2")
        util.save_kv_config(util.userfile("label_config"),
                            {"printer": "tcp://ql.local:9100", "model": "QL-700",
                             "profile": "dk22205"})
        with patch.object(client_interface, "get_user_auth_tokens",
                          return_value=("t", "s")):
            r = client.get("/api/settings", headers=_auth())
        data = r.get_json()
        assert data["discogs"] == {"connected": True}
        assert data["beatport"] == {"username": "dj", "password_set": True}
        assert data["printer"] == {"printer": "tcp://ql.local:9100",
                                   "model": "QL-700", "profile": "dk22205"}
        assert data["choices"] == _CHOICES
        assert b"hunter2" not in r.data

    def test_defaults_when_nothing_is_saved(self, client, token, choices):
        import util, client_interface
        cfg = util.userfile("label_config")
        if os.path.exists(cfg):
            os.unlink(cfg)
        with patch.object(client_interface, "get_user_auth_tokens",
                          return_value=(None, None)):
            data = client.get("/api/settings", headers=_auth()).get_json()
        assert data["discogs"] == {"connected": False}
        assert data["printer"] == {"printer": "", "model": "QL-1110NWB",
                                   "profile": "dk22243"}


class TestSettingsDiscogs:
    def _pending(self):
        import client_interface
        return client_interface.PendingAuthorization(
            "https://www.discogs.com/oauth/authorize?oauth_token=rt", "rt", "rs")

    def test_begin_returns_the_link_and_keeps_the_request_token(self, client, token):
        with patch("client_interface.begin_authorization", return_value=self._pending()):
            r = client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        assert r.get_json() == {"url": "https://www.discogs.com/oauth/authorize?oauth_token=rt"}
        assert b"rs" not in r.data            # the request secret stays on the server

    def test_complete_uses_the_pending_sign_in(self, client, token):
        with patch("client_interface.begin_authorization", return_value=self._pending()):
            client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        with patch("client_interface.complete_authorization") as complete:
            r = client.post("/api/settings/discogs/complete", headers=_auth(),
                            json={"code": "ABC"})
        assert r.status_code == 200 and r.get_json() == {"connected": True}
        complete.assert_called_once_with(self._pending(), "ABC")
        assert dt_server._pending_discogs is None

    def test_complete_without_begin(self, client, token):
        with patch("client_interface.complete_authorization") as complete:
            r = client.post("/api/settings/discogs/complete", headers=_auth(),
                            json={"code": "ABC"})
        assert r.status_code == 409
        complete.assert_not_called()

    def test_rejected_code_reports_and_keeps_nothing(self, client, token):
        import client_interface
        with patch("client_interface.begin_authorization", return_value=self._pending()):
            client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        with patch("client_interface.complete_authorization",
                   side_effect=client_interface.ClientException("Discogs rejected the code")):
            r = client.post("/api/settings/discogs/complete", headers=_auth(),
                            json={"code": "BAD"})
        assert r.status_code == 400
        assert "rejected" in r.get_json()["error"]
        assert dt_server._pending_discogs is None

    def test_pending_sign_in_expires(self, client, token):
        with patch("client_interface.begin_authorization", return_value=self._pending()):
            client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        later = time.time() + dt_server._DISCOGS_PENDING_TTL_S + 1
        with patch.object(dt_server.time, "time", return_value=later), \
             patch("client_interface.complete_authorization") as complete:
            r = client.post("/api/settings/discogs/complete", headers=_auth(),
                            json={"code": "ABC"})
        assert r.status_code == 409
        complete.assert_not_called()

    def test_begin_failure_is_reported(self, client, token):
        import client_interface
        with patch("client_interface.begin_authorization",
                   side_effect=client_interface.ClientException("Discogs refused")):
            r = client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        assert r.status_code == 502 and "refused" in r.get_json()["error"]


class TestSettingsBeatport:
    def test_saves_then_checks(self, client, token):
        with patch("beatport.update_credentials") as save, \
             patch("beatport.check_connection", return_value=1):
            r = client.post("/api/settings/beatport", headers=_auth(),
                            json={"username": "dj", "password": "pw"})
        save.assert_called_once_with("dj", "pw")
        assert r.get_json() == {"saved": True, "connected": True}

    def test_failed_check_is_reported(self, client, token):
        import beatport
        with patch("beatport.update_credentials"), \
             patch("beatport.check_connection",
                   side_effect=beatport.BeatportError("401 Unauthorized")):
            r = client.post("/api/settings/beatport", headers=_auth(),
                            json={"username": "dj", "password": "bad"})
        assert r.get_json() == {"saved": True, "connected": False,
                                "error": "401 Unauthorized"}

    def test_non_string_fields_are_rejected(self, client, token):
        with patch("beatport.update_credentials") as save:
            r = client.post("/api/settings/beatport", headers=_auth(),
                            json={"username": ["x"], "password": 5})
        assert r.status_code == 400
        save.assert_not_called()


class TestSettingsPrinter:
    def _post(self, client, **fields):
        body = {"printer": "tcp://ql.local:9100", "model": "QL-1110NWB",
                "profile": "dk22243", **fields}
        return client.post("/api/settings/printer", headers=_auth(), json=body)

    def test_saves_through_dt_label(self, client, token):
        """The real dt_label writes label_config, as `dt_label --printer` does."""
        import util
        r = self._post(client)
        assert r.status_code == 200, r.get_json()
        cfg = util.load_kv_config(util.userfile("label_config"))
        assert (cfg["printer"], cfg["model"], cfg["profile"]) == \
            ("tcp://ql.local:9100", "QL-1110NWB", "dk22243")

    @pytest.mark.parametrize("printer", [
        "tcp://ql.local:9100\nprofile=dk22243",   # would add a line to label_config
        "tcp://ql.local:9100\n",                  # `$` matches before a final newline
        "tcp://ql local:9100",
        "--label-profile=dk22243",
        "http://ql.local",
        "",
    ])
    def test_bad_printer_urls_are_refused(self, client, token, choices, printer):
        with patch.object(dt_server, "_save_printer_config") as save:
            r = self._post(client, printer=printer)
        assert r.status_code == 400
        save.assert_not_called()

    @pytest.mark.parametrize("printer", [
        "tcp://192.168.1.50:9100", "tcp://brn94ddf8a9c192.local:9100",
        "tcp://ql.local", "usb://0x04f9:0x2044", "file:///dev/usb/lp0",
    ])
    def test_printer_urls_brother_ql_accepts(self, client, token, choices, printer):
        with patch.object(dt_server, "_save_printer_config") as save:
            assert self._post(client, printer=printer, model="QL-700").status_code == 200
        save.assert_called_once_with(printer, "QL-700", "dk22243")

    def test_unknown_model_or_profile_is_refused(self, client, token, choices):
        with patch.object(dt_server, "_save_printer_config") as save:
            assert self._post(client, model="QL-9999").status_code == 400
            assert self._post(client, profile="dk9999").status_code == 400
        save.assert_not_called()


class TestSettingsPrinterSearch:
    FOUND = [{"name": "Brother QL-1110NWB", "address": "tcp://BRN94DDF8A9C192.local:9100",
              "model": "QL-1110NWB"}]

    def _run(self, printers):
        def run(cmd, **kw):
            assert "--find-printers" in cmd and "--json" in cmd
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"printers": printers}), "")
        return patch.object(dt_server.subprocess, "run", side_effect=run)

    def test_needs_the_token(self, client, token):
        with self._run(self.FOUND) as run:
            assert client.get("/api/settings/printers").status_code == 403
        run.assert_not_called()

    def test_lists_what_dt_label_finds(self, client, token, choices):
        with self._run(self.FOUND):
            r = client.get("/api/settings/printers", headers=_auth())
        assert r.status_code == 200
        assert r.get_json() == {"printers": self.FOUND}

    def test_only_what_could_be_saved_is_offered(self, client, token, choices):
        """The same rules as saving: an address _PRINTER_URL accepts and a
        model dt_label knows."""
        odd = [{"name": "x", "address": "tcp://h.local:9100\nprofile=x", "model": "QL-700"},
               {"name": "y", "address": "tcp://h.local:9100", "model": "HL-L2460DW"},
               {"name": 5, "address": "tcp://h.local:9100", "model": "QL-700"},
               {"name": "z", "address": "tcp://h.local:9100\n", "model": "QL-700"}]
        with self._run(self.FOUND + odd):
            r = client.get("/api/settings/printers", headers=_auth())
        assert r.get_json() == {"printers": self.FOUND}

    def test_a_failed_search_is_an_empty_list(self, client, token, choices):
        with patch.object(dt_server.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("dt_label", 10)):
            r = client.get("/api/settings/printers", headers=_auth())
        assert r.status_code == 200 and r.get_json() == {"printers": []}


class TestSettingsHeaders:
    def test_page_headers(self, client, token):
        r = client.get(f"/settings?token={TOKEN}")
        # The token is in the address bar, and the page links out to Discogs.
        assert r.headers["Referrer-Policy"] == "no-referrer"
        csp = r.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in csp       # no clickjacking via iframes
        assert "default-src 'none'" in csp
        assert "no-store" in r.headers["Cache-Control"]

    def test_inline_script_runs_only_with_this_responses_nonce(self, client, token):
        import re as _re
        r = client.get(f"/settings?token={TOKEN}")
        nonce = _re.search(r"'nonce-([^']+)'", r.headers["Content-Security-Policy"]).group(1)
        assert f'<script nonce="{nonce}">'.encode() in r.data
        r2 = client.get(f"/settings?token={TOKEN}")
        assert nonce.encode() not in r2.data

    def test_api_headers(self, client, token, choices):
        import client_interface
        with patch.object(client_interface, "get_user_auth_tokens", return_value=(None, None)):
            r = client.get("/api/settings", headers=_auth())
        assert "no-store" in r.headers["Cache-Control"]
        assert r.headers["Referrer-Policy"] == "no-referrer"

    def test_only_a_discogs_link_is_passed_on(self, client, token):
        import client_interface
        odd = client_interface.PendingAuthorization("https://evil.example/x", "rt", "rs")
        with patch("client_interface.begin_authorization", return_value=odd):
            r = client.post("/api/settings/discogs/begin", headers=_auth(), json={})
        assert r.status_code == 502
        assert dt_server._pending_discogs is None


class TestSettingsToken:
    def _start(self, monkeypatch, env_token=None):
        """Run main() up to app.run, without a worker thread or a server."""
        if env_token is None:
            monkeypatch.delenv("DT_SETTINGS_TOKEN", raising=False)
        else:
            monkeypatch.setenv("DT_SETTINGS_TOKEN", env_token)
        monkeypatch.setattr(sys, "argv", ["dt_server", "--port", "5680"])
        with patch.object(dt_server, "start_worker"), \
             patch.object(dt_server.app, "run"):
            dt_server.main()

    def test_url_goes_to_a_private_file_not_the_log(self, monkeypatch, capsys):
        import util
        self._start(monkeypatch)
        tok = dt_server._settings_token
        assert len(tok) >= 32
        path = util.userfile("settings_url")
        assert open(path).read().strip() == f"http://localhost:5680/settings?token={tok}"
        assert os.stat(path).st_mode & 0o777 == 0o600
        out = capsys.readouterr()
        assert tok not in out.out and tok not in out.err
        assert path in out.out

    def test_each_launch_gets_a_new_token(self, monkeypatch):
        self._start(monkeypatch); first = dt_server._settings_token
        self._start(monkeypatch)
        assert dt_server._settings_token != first

    def test_the_menu_app_can_supply_it(self, monkeypatch):
        self._start(monkeypatch, env_token="from-the-menu-app-0123456789abcdef")
        assert dt_server._settings_token == "from-the-menu-app-0123456789abcdef"


class TestParentWatch:
    """Started by the menu app, dt_server exits when the app goes, even if the
    app crashed or was killed, so it never holds the port for a dead app."""

    def test_exits_when_the_parent_changes(self):
        ppids = iter([100, 100, 1])
        exits = []
        dt_server._watch_parent(100, getppid=lambda: next(ppids),
                                exit=exits.append, sleep=lambda s: None)
        assert exits == [0]

    def test_started_only_with_a_parent_pid(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["dt_server"])
        for env, expected in ((None, 0), ("4242", 1)):
            if env is None:
                monkeypatch.delenv("DT_PARENT_PID", raising=False)
            else:
                monkeypatch.setenv("DT_PARENT_PID", env)
            with patch.object(dt_server, "start_worker"), \
                 patch.object(dt_server.app, "run"), \
                 patch.object(dt_server.threading, "Thread") as thread:
                dt_server.main()
            watchers = [c for c in thread.call_args_list
                        if c.kwargs.get("target") is dt_server._watch_parent]
            assert len(watchers) == expected
            if expected:
                assert watchers[0].kwargs["args"] == (4242,)
