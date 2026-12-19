"""Tests for ext/chrome_store.py (prepare_chrome.sh) and the extension icons.

Nothing here starts Chrome or reaches Google: the popup page is checked as
built, and the OAuth steps run against stand-ins (the sign-in receiver over
real loopback HTTP, which the network guard allows).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import threading
import urllib.parse
import urllib.request

import pytest
from PIL import Image

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "chrome_store", os.path.join(_ROOT, "ext", "chrome_store.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cs = _load()


def _manifest():
    with open(os.path.join(_ROOT, "ext", "chrome", "manifest.json")) as f:
        return json.load(f)


# ─── Listing ──────────────────────────────────────────────────────────────────

class TestPermissions:
    def test_every_permission_is_justified_and_nothing_else(self):
        """Google reviews each justification against the manifest; a missing
        one blocks submission, a stale one invites questions."""
        assert cs.check_permissions(_manifest()) == []

    def test_a_new_permission_is_caught(self):
        m = _manifest()
        m["permissions"].append("downloads")
        assert cs.check_permissions(m) == ["no justification for permission 'downloads'"]

    def test_a_dropped_permission_is_caught(self):
        m = _manifest()
        m["permissions"].remove("alarms")
        assert any("'alarms'" in p for p in cs.check_permissions(m))

    def test_a_remote_host_contradicts_the_privacy_answers(self):
        m = _manifest()
        m["host_permissions"].append("https://example.com/*")
        assert any("not localhost" in p for p in cs.check_permissions(m))


class TestListing:
    def test_has_every_answer(self):
        m = _manifest()
        text = cs.listing_markdown(m, ["x.zip", "icon-128.png"])
        for needed in (cs.DESCRIPTION, cs.SINGLE_PURPOSE, cs.HOST_PERMISSIONS,
                       *cs.PERMISSIONS.values(), "Unlisted", m["version"], "x.zip"):
            assert needed in text

    def test_description_fits_and_names_the_app(self):
        assert len(cs.DESCRIPTION) < 16000
        assert cs.REPO_URL in cs.DESCRIPTION
        assert "localhost" in cs.DESCRIPTION


# ─── Images ───────────────────────────────────────────────────────────────────

class TestExtensionIcons:
    @pytest.mark.parametrize("px", [16, 32, 48, 96, 128])
    def test_sizes(self, px):
        img = Image.open(os.path.join(_ROOT, "ext", "shared", "icons", f"icon-{px}.png"))
        assert img.size == (px, px) and img.mode == "RGBA"

    def test_store_icon_is_96_of_128(self):
        """The store's rule for square icons: 96 px of art, 16 px of
        transparent padding (a faint glow may reach into it)."""
        img = Image.open(os.path.join(_ROOT, "ext", "shared", "icons", "icon-128.png"))
        solid = img.getchannel("A").point(lambda a: 255 if a > 200 else 0).getbbox()
        assert solid == (16, 16, 112, 112)
        assert img.getpixel((0, 0))[3] == 0

    def test_toolbar_icon_fills_its_canvas(self):
        img = Image.open(os.path.join(_ROOT, "ext", "shared", "icons", "icon-16.png"))
        assert img.getchannel("A").getbbox() == (0, 0, 16, 16)

    def test_checked_in_icons_are_what_make_icons_draws(self):
        mi = cs.make_icons_module()
        for px in (16, 128):
            path = os.path.join(_ROOT, "ext", "shared", "icons", f"icon-{px}.png")
            from PIL import ImageChops
            diff = ImageChops.difference(mi.extension_icon(px), Image.open(path).convert("RGBA"))
            assert max(hi for lo, hi in diff.getextrema()) <= 2, \
                f"{path} is stale: run packaging/make_icons.py"


class TestPromoTiles:
    @pytest.mark.parametrize("size", [(440, 280), (1400, 560)])
    def test_size_and_no_transparency(self, size):
        tile = cs.make_icons_module().promo_tile(*size)
        assert tile.size == size and tile.mode == "RGB"

    def test_fills_the_region_with_colour(self):
        """No white or light grey border: the store's advice for tiles."""
        tile = cs.make_icons_module().promo_tile(440, 280)
        for xy in ((0, 0), (439, 0), (0, 279), (439, 279)):
            r, g, b = tile.getpixel(xy)
            assert r - b > 80


class TestScreenshots:
    def test_sample_label_is_drawn_offline(self):
        label, make_font = cs.sample_label()
        assert label.width == 1164 and label.height > 600

    def test_two_1280x800(self):
        label, make_font = cs.sample_label()
        popup = Image.new("RGB", (480, 900), (26, 26, 26))
        shots = cs.screenshots(popup, label, make_font)
        assert [s.size for s in shots] == [(1280, 800)] * 2
        assert all(s.mode == "RGB" for s in shots)

    def test_popup_page_loads_the_stub_before_popup_js(self, tmp_path):
        subprocess.run([os.path.join(_ROOT, "build_ext.sh"), "chrome"], check=True,
                       capture_output=True)
        page = cs.stub_popup(os.path.join(_ROOT, "chrome-ext"), str(tmp_path))
        html = open(page).read()
        assert html.index('src="stub.js"') < html.index('src="popup.js"')
        stub = open(os.path.join(os.path.dirname(page), "stub.js")).read()
        assert "globalThis.browser" in stub and str(cs.SAMPLE_RELEASE["id"]) in stub

    def test_stub_has_every_runtime_call_the_popup_makes(self):
        """popup.js calling an API the stub lacks throws at load, and the
        screenshot shows an empty popup (runtime.getManifest, from 2.8)."""
        import re
        with open(os.path.join(_ROOT, "ext", "shared", "popup.js")) as f:
            used = set(re.findall(r"api\.runtime\.(\w+)", f.read()))
        stub = re.search(r"runtime: \{(.*)$", cs.POPUP_STUB, re.M).group(1)
        assert used and used <= set(re.findall(r"(\w+):", stub))

    def test_stub_shows_real_versions(self, tmp_path):
        import app_core
        subprocess.run([os.path.join(_ROOT, "build_ext.sh"), "chrome"], check=True,
                       capture_output=True)
        page = cs.stub_popup(os.path.join(_ROOT, "chrome-ext"), str(tmp_path))
        stub = open(os.path.join(os.path.dirname(page), "stub.js")).read()
        with open(os.path.join(_ROOT, "ext", "chrome", "manifest.json")) as f:
            version = json.load(f)["version"]
        assert f'version: "{version}"' in stub
        assert f'app_version: "{app_core.APP_VERSION}"' in stub


# ─── Credentials ──────────────────────────────────────────────────────────────

class TestClientJson:
    def test_desktop_client(self, tmp_path):
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"installed": {"client_id": "id", "client_secret": "s"}}))
        assert cs.read_client_json(str(p)) == ("id", "s")

    def test_web_client_is_refused(self, tmp_path):
        """A Web application client can't redirect to a loopback port."""
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"web": {"client_id": "id", "client_secret": "s"}}))
        with pytest.raises(SystemExit, match="Desktop app"):
            cs.read_client_json(str(p))


class TestSignIn:
    def test_auth_url(self):
        verifier, challenge = cs.pkce_pair()
        assert challenge == base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = cs.auth_request_url("cid", "http://127.0.0.1:5000", "st", challenge)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        assert url.startswith(cs.AUTH_URL)
        assert q == {"client_id": "cid", "redirect_uri": "http://127.0.0.1:5000",
                     "response_type": "code", "scope": cs.SCOPE, "access_type": "offline",
                     "prompt": "consent", "state": "st", "code_challenge": challenge,
                     "code_challenge_method": "S256"}

    def test_exchange(self):
        sent = {}

        def post(url, fields):
            sent.update(fields, url=url)
            return {"refresh_token": "rt", "access_token": "at"}
        assert cs.exchange_code("cid", "sec", "code", "http://127.0.0.1:1", "ver", post) == "rt"
        assert sent["url"] == cs.TOKEN_URL
        assert sent["grant_type"] == "authorization_code" and sent["code_verifier"] == "ver"

    def test_no_refresh_token_is_an_error(self):
        with pytest.raises(SystemExit, match="invalid_grant"):
            cs.exchange_code("c", "s", "x", "r", "v", lambda u, f: {"error": "invalid_grant"})

    def _sign_in(self, query_for):
        """Run receive_code with a 'browser' that follows the redirect."""
        def open_url(redirect):
            def visit():
                urllib.request.urlopen(f"{redirect}/?{urllib.parse.urlencode(query_for)}").read()
            threading.Thread(target=visit).start()
        return cs.receive_code("good-state", open_url, timeout=10)

    def test_receives_the_code(self):
        code, redirect = self._sign_in({"code": "abc", "state": "good-state"})
        assert code == "abc" and redirect.startswith("http://127.0.0.1:")

    def test_wrong_state_is_refused(self):
        with pytest.raises(SystemExit, match="another request"):
            self._sign_in({"code": "abc", "state": "forged"})

    def test_refusal_is_reported(self):
        with pytest.raises(SystemExit, match="access_denied"):
            self._sign_in({"error": "access_denied", "state": "good-state"})


class TestCwsAuth:
    def test_written_0600_and_merged(self, tmp_path):
        path = str(tmp_path / "d" / "cws_auth")
        cs.save_cws_auth(path, {"CWS_ITEM_ID": "a" * 32, "CWS_PUBLISHER_ID": "p"})
        cs.save_cws_auth(path, {"CWS_REFRESH_TOKEN": "rt=="})
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert cs.load_cws_auth(path) == {"CWS_ITEM_ID": "a" * 32, "CWS_PUBLISHER_ID": "p",
                                          "CWS_REFRESH_TOKEN": "rt=="}

    def test_publish_chrome_reads_it(self, tmp_path):
        """The same KEY=VALUE reading publish_chrome.sh does, '=' in values kept."""
        path = str(tmp_path / "cws_auth")
        cs.save_cws_auth(path, {"CWS_CLIENT_SECRET": "a=b", "CWS_ITEM_ID": "x"})
        out = subprocess.run(["bash", "-c", '''
            while IFS='=' read -r key value; do printf -v "$key" '%s' "$value"; done < "$1"
            echo "$CWS_CLIENT_SECRET|$CWS_ITEM_ID"''', "-", path],
            capture_output=True, text=True, check=True).stdout
        assert out.strip() == "a=b|x"

    def test_line_breaks_refused(self, tmp_path):
        with pytest.raises(ValueError):
            cs.save_cws_auth(str(tmp_path / "c"), {"CWS_ITEM_ID": "x\nCWS_EVIL=1"})

    def test_existing_file_tightened(self, tmp_path):
        path = tmp_path / "cws_auth"
        path.write_text("CWS_ITEM_ID=x\n")
        path.chmod(0o644)
        cs.save_cws_auth(str(path), {"CWS_PUBLISHER_ID": "p"})
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


class TestItemId:
    ID = "abcdefghijklmnopabcdefghijklmnop"

    @pytest.mark.parametrize("text", [
        ID, f"  {ID}\n",
        f"https://chrome.google.com/webstore/devconsole/0b1c2d3e-aaaa/{ID}/edit",
        f"https://chromewebstore.google.com/detail/discogs-label-printer/{ID}",
    ])
    def test_found(self, text):
        assert cs.parse_item_id(text) == self.ID

    @pytest.mark.parametrize("text", ["", "abc", "z" * 32, "a" * 33])
    def test_not_found(self, text):
        assert cs.parse_item_id(text) is None
