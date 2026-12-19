#!/usr/bin/env python3
"""Everything the Chrome Web Store needs that a script can make.

Run through prepare_chrome.sh, which builds and zips the extension first:

    chrome_store.py assets OUT_DIR EXT_DIR      images and listing text
    chrome_store.py credentials [CLIENT_JSON]   API sign-in for publish_chrome.sh

What it can't do is Google's: the Web Store API can neither create an item
nor fill in its listing, so the first upload and the listing are made by hand
in the dashboard, from what `assets` writes.  See docs/chrome-webstore-setup.md.

assets
  icon-128.png             the store icon (the extension's own, which the zip
                           carries too: 96 px of art, 16 px of padding)
  screenshot-1.png, -2.png 1280x800: the real popup.html, rendered by headless
                           Chrome with the extension APIs and dt_server stubbed,
                           beside a label dt_label really drew (from sample data)
  promo-small.png          440x280 and 1400x560 tiles: no text, saturated,
  promo-marquee.png        filling the region, as the store asks
  listing.md               every field to paste, the privacy answers, and a
                           justification for each permission the manifest asks

credentials
  Signs in through the browser with a loopback redirect (an OAuth "Desktop
  app" client), not the OAuth Playground, and writes ~/.discogstool/cws_auth.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app_core  # noqa: E402

REPO_URL = f"https://github.com/{app_core.GITHUB_REPO}"
DASHBOARD_URL = "https://chrome.google.com/webstore/devconsole/"
SCOPE = "https://www.googleapis.com/auth/chromewebstore"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://chromewebstore.googleapis.com/v2"

# ── Listing text ──────────────────────────────────────────────────────────────

SINGLE_PURPOSE = (
    "Sends the Discogs release you are viewing to DiscogsTool, a program running "
    "on your own computer, which prints a sleeve label for that record.")

# One per manifest permission; tests/test_chrome_store.py fails if the manifest
# asks for anything not justified here, or this justifies something it dropped.
PERMISSIONS = {
    "activeTab": "Reads the address of the current tab when the popup opens, to "
                 "find the Discogs release ID in it.",
    "tabs": "Turns the toolbar button on only for discogs.com pages, which means "
            "reading each tab's address as it changes (tabs.onUpdated, onActivated).",
    "contextMenus": "Adds \"Print Label\" to the right-click menu of links to "
                    "Discogs releases.",
    "notifications": "Says when a label printed from the right-click menu fails, "
                     "since there is no popup open to show it.",
    "storage": "Remembers the port DiscogsTool listens on, if the user changes it.",
    "alarms": "Refreshes the toolbar badge (labels queued or failed) once a minute "
              "while print jobs are outstanding.",
}
HOST_PERMISSIONS = (
    "Sends print requests to DiscogsTool, a program on the user's own computer, at "
    "http://localhost:5679, and reads its progress to show it. The extension "
    "contacts no other server.")

DESCRIPTION = f"""\
Print a sleeve label for any record from its Discogs release page.

Discogs Label Printer is the browser half of DiscogsTool, a free Mac app for vinyl collectors. Open a release on discogs.com and click the toolbar button, or right-click a link to a release, and DiscogsTool prints a label for the record's sleeve on a Brother QL label printer:

• artist, title, label, catalogue number, year and styles
• the tracklist by side, with remix, vocal and production credits
• each track's tempo in BPM, or a space to write it in
• a QR code back to the release on Discogs

You can preview a label as an image instead of printing it, give each disc of a box set its own label, or leave the BPMs off. The popup shows each label's progress, from looking up the release to sending it to the printer.

Requires DiscogsTool running on the same computer: {REPO_URL}

The extension talks only to DiscogsTool at http://localhost. It collects no data and contacts no other server."""


def check_permissions(manifest: dict) -> list:
    """Problems with PERMISSIONS against the manifest; empty when they agree."""
    asked = set(manifest.get("permissions", []))
    problems = [f"no justification for permission {p!r}" for p in sorted(asked - set(PERMISSIONS))]
    problems += [f"justification for {p!r}, which the manifest doesn't ask for"
                 for p in sorted(set(PERMISSIONS) - asked)]
    hosts = manifest.get("host_permissions", [])
    for h in hosts:
        if not re.match(r"^http://(localhost|127\.0\.0\.1)/\*$", h):
            problems.append(f"host permission {h!r} is not localhost: HOST_PERMISSIONS "
                            "says the extension contacts no other server")
    return problems


def listing_markdown(manifest: dict, files: list) -> str:
    def block(text):
        return "```\n" + text + "\n```"
    perms = "\n\n".join(f"**{name}**\n\n" + block(PERMISSIONS[name])
                        for name in manifest.get("permissions", []))
    images = "\n".join(f"- `{f}`" for f in files)
    return f"""\
# Chrome Web Store listing — {manifest['name']} {manifest['version']}

Made by `prepare_chrome.sh`; paste each block into the dashboard field named
above it. Name, summary and version come from the zip's manifest.

## Package

Upload `{files[0]}`: **Add new item** for the first one. After that,
`./publish_chrome.sh` uploads and submits new versions.

## Store listing

**Description**

{block(DESCRIPTION)}

**Category:** Tools  ·  **Language:** English

**Graphic assets** (all in this folder):

{images}

**Homepage URL**

{block(REPO_URL)}

**Support URL**

{block(REPO_URL + "/issues")}

## Privacy

**Single purpose**

{block(SINGLE_PURPOSE)}

**Permission justifications**

{perms}

**Host permission justification**

{block(HOST_PERMISSIONS)}

**Are you using remote code?** No, I am not using remote code.

**Data usage:** tick none of the data types. Everything the extension reads
(the tab's address) goes only to DiscogsTool on the same computer. Then tick
all three certifications.

**Privacy policy URL:** not needed, since no user data is collected.

## Account

The dashboard's **Settings** page (the account's, not the item's) needs a
contact email, verified through the link Google sends, before anything can
be published.

## Distribution

**Visibility: Unlisted.** Then **Submit for review**. Publishing once by hand
with this visibility matters: the API refuses to publish after a visibility
change until that has happened.

Then, for publish_chrome.sh: `./prepare_chrome.sh --credentials`
"""


# ── Images ────────────────────────────────────────────────────────────────────

def _load(name: str, path: str):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def make_icons_module():
    return _load("make_icons", os.path.join(ROOT, "packaging", "make_icons.py"))


# Sample data, fictional on purpose: the screenshots shouldn't attribute BPMs
# that were never measured to real records.
SAMPLE_RELEASE = {
    "id": 4815162,
    "title": "Night Transmissions",
    "year": 2024,
    "country": "Germany",
    "artists": [{"name": "The Dub Collective", "anv": "", "id": 1}],
    "labels": [{"name": "Example Records", "catno": "EXR 012"}],
    "styles": ["Deep House", "Dub Techno"],
    "genres": ["Electronic"],
    "extraartists": [],
    "tracklist": [
        {"position": "A1", "type_": "track", "duration": "6:42",
         "title": "Night Transmission", "extraartists": []},
        {"position": "A2", "type_": "track", "duration": "7:15",
         "title": "Night Transmission (Morning Dub)",
         "extraartists": [{"name": "Ana Lima", "anv": "", "role": "Remix", "id": 2}]},
        {"position": "B1", "type_": "track", "duration": "6:58",
         "title": "Low Signal", "extraartists": []},
        {"position": "B2", "type_": "track", "duration": "5:51",
         "title": "Carrier Wave",
         "extraartists": [{"name": "Maya Ito", "anv": "", "role": "Vocals", "id": 3}]},
    ],
}
SAMPLE_BPMS = {i: {"bpm": bpm} for i, bpm in enumerate((122, 120, 124, 118))}
SAMPLE_TITLE = "The Dub Collective – Night Transmissions"


def sample_label():
    """A label dt_label really draws, from SAMPLE_RELEASE, without the network."""
    import argparse
    import client_interface
    dt_label = _load("dt_label", os.path.join(ROOT, "dt_label"))
    release = client_interface.DiscogsRelease.__new__(client_interface.DiscogsRelease)
    release.rid = SAMPLE_RELEASE["id"]
    release.data = json.loads(json.dumps(SAMPLE_RELEASE))
    release.totaltracks = len(release.data["tracklist"])
    release.imgdata = None
    profile = dt_label.LABEL_PROFILES[dt_label.DEFAULT_PROFILE]
    labels = dt_label.render_labels_for_release(
        release, argparse.Namespace(split=False, discs=None), profile, bpms=SAMPLE_BPMS)
    return labels[0][1], dt_label.make_font


POPUP_STUB = """\
// Stand-ins for the extension APIs and dt_server, so the real popup.js
// renders a print in progress with neither an extension nor a server.
(() => {
  const RELEASE = %(release)d, TITLE = %(title)s;
  const reply = (body) => Promise.resolve(new Response(JSON.stringify(body),
      { headers: { "Content-Type": "application/json" } }));
  globalThis.browser = {
    storage: { local: { get: async () => ({}), set: async () => {} } },
    tabs: { query: async () => [{ url: `https://www.discogs.com/release/${RELEASE}` }],
            create: async () => {} },
    runtime: { sendMessage: async () => {}, getManifest: () => ({ version: %(version)s }) },
  };
  globalThis.fetch = (url) => {
    url = String(url);
    if (url.endsWith("/status"))
      return reply({ app_version: %(app_version)s,
                     discogs: { status: "ok" }, beatport: { status: "ok" } });
    if (url.endsWith("/progress"))
      return reply({ depth: 1, queued: [], recent: [], failures: 0, current: {
        id: 1, release_id: String(RELEASE), title: TITLE, kind: "print", state: "running",
        stages: { lookup: { state: "done" }, samples: { state: "done" },
                  bpm: { state: "progress", done: 3, total: 4 },
                  render: { state: "pending" }, print: { state: "pending" } } } });
    return Promise.reject(new Error("offline"));
  };
})();
"""


def stub_popup(ext_dir: str, work: str) -> str:
    """A copy of the built extension whose popup.html loads POPUP_STUB first.
    Returns the copy's popup.html."""
    page_dir = os.path.join(work, "popup")
    shutil.copytree(ext_dir, page_dir)
    with open(os.path.join(page_dir, "manifest.json")) as f:
        version = json.load(f)["version"]
    with open(os.path.join(page_dir, "stub.js"), "w") as f:
        f.write(POPUP_STUB % {"release": SAMPLE_RELEASE["id"],
                              "title": json.dumps(SAMPLE_TITLE),
                              "version": json.dumps(version),
                              "app_version": json.dumps(app_core.APP_VERSION)})
    html_path = os.path.join(page_dir, "popup.html")
    with open(html_path) as f:
        html = f.read()
    tag = '<script src="popup.js"></script>'
    if html.count(tag) != 1:
        raise RuntimeError("popup.html no longer loads popup.js the way stub_popup expects")
    with open(html_path, "w") as f:
        f.write(html.replace(tag, '<script src="stub.js"></script>\n  ' + tag))
    return html_path


def find_chrome():
    for path in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        if os.path.exists(path):
            return path
    return shutil.which("google-chrome") or shutil.which("chromium")


def render_popup(chrome: str, ext_dir: str, work: str, scale: int = 2):
    """The popup as Chrome draws it, cropped to its content."""
    from PIL import Image, ImageChops
    page = stub_popup(ext_dir, work)
    shot = os.path.join(work, "popup.png")
    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
         "--no-default-browser-check", "--disable-background-networking",
         "--disable-component-update", "--disable-sync",
         f"--user-data-dir={os.path.join(work, 'profile')}",
         f"--force-device-scale-factor={scale}", "--window-size=240,900",
         "--virtual-time-budget=3000", f"--screenshot={shot}",
         "file://" + urllib.parse.quote(page)],
        check=True, capture_output=True, timeout=120)
    img = Image.open(shot).convert("RGB")
    bg = Image.new("RGB", img.size, img.getpixel((img.width - 1, img.height - 1)))
    box = ImageChops.difference(img, bg).getbbox()
    bottom = min(img.height, box[3] + 12 * scale) if box else img.height
    return img.crop((0, 0, img.width, bottom))


def _fit(img, w, h):
    from PIL import Image
    s = min(w / img.width, h / img.height)
    return img.resize((round(img.width * s), round(img.height * s)), Image.LANCZOS)


def _canvas(size=(1280, 800)):
    mi = make_icons_module()
    return mi._vertical_gradient(size, (52, 52, 58), (22, 22, 26)).convert("RGB")


def _shadowed(canvas, img, xy, radius=0):
    from PIL import Image, ImageDraw, ImageFilter
    x, y = xy
    shadow = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle(
        [x, y + 10, x + img.width, y + img.height + 10], radius, fill=150)
    canvas.paste((0, 0, 0), (0, 0), shadow.filter(ImageFilter.GaussianBlur(18)))
    if radius:
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, img.width - 1, img.height - 1],
                                               radius, fill=255)
        canvas.paste(img, xy, mask)
    else:
        canvas.paste(img, xy)


def screenshots(popup, label, make_font) -> list:
    """Two 1280x800 screenshots: the popup beside its label, and the label
    with what's on it."""
    from PIL import ImageDraw
    shots = []

    one = _canvas()
    d = ImageDraw.Draw(one)
    d.text((640, 64), "Print a sleeve label from any Discogs release", anchor="mm",
           font=make_font("bold", 40), fill=(245, 240, 232))
    p = _fit(popup, 400, 660)
    lab = _fit(label, 1280 - 3 * 64 - p.width, 660)
    top = 116
    _shadowed(one, p, (64, top), radius=12)
    _shadowed(one, lab, (128 + p.width, top))
    shots.append(one)

    two = _canvas()
    d = ImageDraw.Draw(two)
    lab = _fit(label, 640, 700)
    _shadowed(two, lab, (64, (800 - lab.height) // 2))
    x = 64 + lab.width + 64
    orange = (230, 150, 86)
    points = [("Every track, by side", "with remix, vocal and production credits"),
              ("BPM for each track", "measured from Beatport previews"),
              ("A QR code", "back to the release on Discogs")]
    head_font, sub_font = make_font("bold", 36), make_font("regular", 24)
    room = 1280 - 48 - x
    y = 400 - len(points) * 120 // 2
    for head, sub in points:
        for text, font in ((head, head_font), (sub, sub_font)):
            if d.textlength(text, font=font) > room:
                raise RuntimeError(f"screenshot text doesn't fit: {text!r}")
        d.text((x, y), head, font=head_font, fill=orange)
        d.text((x, y + 48), sub, font=sub_font, fill=(220, 216, 210))
        y += 120
    shots.append(two)
    return shots


def write_assets(out: str, ext_dir: str) -> list:
    """Write the images and listing.md into out.  Returns the image names."""
    with open(os.path.join(ext_dir, "manifest.json")) as f:
        manifest = json.load(f)
    problems = check_permissions(manifest)
    if problems:
        raise SystemExit("error: " + "\n       ".join(problems))
    mi = make_icons_module()
    names = []

    shutil.copy(os.path.join(ext_dir, "icons", "icon-128.png"), os.path.join(out, "icon-128.png"))
    names.append("icon-128.png  (store icon, 128x128)")

    chrome = find_chrome()
    if chrome:
        label, make_font = sample_label()
        with tempfile.TemporaryDirectory() as work:
            popup = render_popup(chrome, ext_dir, work)
        for i, shot in enumerate(screenshots(popup, label, make_font), 1):
            shot.save(os.path.join(out, f"screenshot-{i}.png"))
            names.append(f"screenshot-{i}.png  (1280x800)")
    else:
        print("warning: no Google Chrome or Chromium found, so no screenshots. "
              "The store needs at least one (1280x800).", file=sys.stderr)

    mi.promo_tile(440, 280).save(os.path.join(out, "promo-small.png"))
    mi.promo_tile(1400, 560).save(os.path.join(out, "promo-marquee.png"))
    names += ["promo-small.png  (small promo tile, 440x280)",
              "promo-marquee.png  (marquee promo tile, 1400x560)"]

    zips = sorted(n for n in os.listdir(out) if n.endswith(".zip"))
    with open(os.path.join(out, "listing.md"), "w") as f:
        f.write(listing_markdown(manifest, zips + names))
    return names


# ── Credentials ───────────────────────────────────────────────────────────────

def read_client_json(path: str):
    """(client_id, client_secret) from the JSON Google Cloud downloads for an
    OAuth client.  Only a Desktop app client may redirect to a loopback port."""
    with open(path) as f:
        data = json.load(f)
    if "installed" not in data:
        kind = next(iter(data), "unknown")
        raise SystemExit(f"error: {os.path.basename(path)} is a {kind!r} client. "
                         "Create a client of type Desktop app instead.")
    c = data["installed"]
    return c["client_id"], c["client_secret"]


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_request_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def _post(url: str, fields: dict) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")


def exchange_code(client_id, client_secret, code, redirect_uri, verifier, post=_post) -> str:
    """The refresh token for an authorization code."""
    reply = post(TOKEN_URL, {"client_id": client_id, "client_secret": client_secret,
                             "code": code, "code_verifier": verifier,
                             "grant_type": "authorization_code", "redirect_uri": redirect_uri})
    token = reply.get("refresh_token")
    if not token:
        raise SystemExit("error: Google gave no refresh token: "
                         + (reply.get("error_description") or reply.get("error") or str(reply)))
    return token


class _Receiver(http.server.BaseHTTPRequestHandler):
    result: dict = {}

    def do_GET(self):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        if "code" not in query and "error" not in query:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result.update(query)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Signed in. You can close this tab and go back to the "
                         "terminal.".encode())

    def log_message(self, *args):
        pass


def receive_code(state: str, open_url, timeout: float = 300):
    """Serve on a loopback port, open the sign-in page via open_url(redirect),
    and return (code, redirect_uri) once Google redirects back."""
    handler = type("Receiver", (_Receiver,), {"result": {}})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        open_url(redirect)
        deadline = threading.Event()
        for _ in range(int(timeout * 10)):
            if handler.result:
                break
            deadline.wait(0.1)
    finally:
        server.shutdown()
        server.server_close()
    got = handler.result
    if not got:
        raise SystemExit("error: no answer from the sign-in page")
    if got.get("error"):
        raise SystemExit(f"error: sign-in refused: {got['error']}")
    if not secrets.compare_digest(got.get("state", ""), state):
        raise SystemExit("error: the sign-in answer was for another request")
    return got["code"], redirect


ITEM_ID = re.compile(r"(?<![a-p])([a-p]{32})(?![a-p])")


def parse_item_id(text: str):
    """The 32-letter item ID, from the ID itself or a dashboard/store URL."""
    m = ITEM_ID.search(text.strip())
    return m.group(1) if m else None


def cws_auth_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".discogstool", "cws_auth")


def load_cws_auth(path: str) -> dict:
    values = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                key, sep, value = line.rstrip("\n").partition("=")
                if sep and re.match(r"^[A-Z_][A-Z0-9_]*$", key):
                    values[key] = value
    return values


def save_cws_auth(path: str, updates: dict) -> None:
    """Merge updates into the KEY=VALUE file publish_chrome.sh reads.  Mode
    0600 before anything is written, as the other credential files."""
    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} contains a line break")
    values = {**load_cws_auth(path), **updates}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        for key, value in values.items():
            f.write(f"{key}={value}\n")


def check_access(values: dict, post=_post) -> str:
    """Sign in with the saved refresh token and read the item's status."""
    token = post(TOKEN_URL, {"client_id": values["CWS_CLIENT_ID"],
                             "client_secret": values["CWS_CLIENT_SECRET"],
                             "refresh_token": values["CWS_REFRESH_TOKEN"],
                             "grant_type": "refresh_token"}).get("access_token")
    if not token:
        return "could not sign in with the saved token"
    url = (f"{API}/publishers/{values['CWS_PUBLISHER_ID']}/items/"
           f"{values['CWS_ITEM_ID']}:fetchStatus")
    try:
        with urllib.request.urlopen(urllib.request.Request(
                url, headers={"Authorization": f"Bearer {token}"}), timeout=30) as r:
            json.load(r)
    except urllib.error.HTTPError as e:
        return f"signed in, but reading the item failed: HTTP {e.code} {e.reason}"
    return ""


CLOUD_STEPS = """\
Once, in Google Cloud (https://console.cloud.google.com), signed in as the
account that owns the Web Store item:

  1. Create a project (any name), then enable the Chrome Web Store API:
     https://console.cloud.google.com/apis/library/chromewebstore.googleapis.com
  2. Google Auth Platform > Branding: fill in the app name and your email.
     Audience: External, and add yourself as a test user. Then Publish app
     (In production): in Testing, the sign-in expires after 7 days.
  3. Clients > Create client > Application type: Desktop app.
     Download its JSON.

Then: ./prepare_chrome.sh --credentials ~/Downloads/client_secret_….json
"""


def run_credentials(argv: list) -> None:
    if not argv:
        print(CLOUD_STEPS)
        return
    client_id, client_secret = read_client_json(argv[0])
    path = cws_auth_path()
    saved = load_cws_auth(path)

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)

    def open_url(redirect):
        url = auth_request_url(client_id, redirect, state, challenge)
        print("Opening Google sign-in in your browser. Sign in as the account that "
              "owns the Web Store item.\nIf no browser opens, visit:\n  " + url)
        webbrowser.open(url)

    code, redirect = receive_code(state, open_url)
    refresh = exchange_code(client_id, client_secret, code, redirect, verifier)
    print("Signed in.")

    def ask(prompt, key):
        old = saved.get(key, "")
        return input(f"{prompt}{f' [{old}]' if old else ''}: ").strip() or old

    publisher = ""
    while not publisher:
        publisher = ask("Publisher ID (dashboard: Publisher > Settings)", "CWS_PUBLISHER_ID")
    item = None
    while not item:
        item = parse_item_id(ask("Item ID, or the item's dashboard address", "CWS_ITEM_ID"))
        if not item:
            print("  That has no 32-letter item ID in it.")
    values = {"CWS_CLIENT_ID": client_id, "CWS_CLIENT_SECRET": client_secret,
              "CWS_REFRESH_TOKEN": refresh, "CWS_PUBLISHER_ID": publisher,
              "CWS_ITEM_ID": item}
    save_cws_auth(path, values)
    print(f"Saved to {path} (readable only by you).")
    problem = check_access(values)
    if problem:
        raise SystemExit(f"error: {problem}. Check the publisher and item IDs, then run "
                         "this again.")
    print("Checked: the Web Store API can read the item. ./publish_chrome.sh is ready.")


def main(argv: list) -> None:
    if argv[:1] == ["assets"] and len(argv) == 3:
        for name in write_assets(argv[1], argv[2]):
            print(f"  {name}")
    elif argv[:1] == ["credentials"]:
        run_credentials(argv[1:])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
