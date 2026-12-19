# discogstool2 — CLAUDE.md

Reference guide for AI-assisted development on this codebase.

---

## Project Purpose

A Python toolkit for digitising vinyl records and managing a Discogs collection. The core workflow:

1. Record vinyl sides in Reaper, exporting WAV files with region markers at track boundaries
2. Run `dt_process` to split by region, fetch metadata from Discogs, peak-normalise, convert to AIFF/ALAC, embed cover art and tags
3. Optionally run `dt_label` (or trigger it via the browser extension + `dt_server`) to print a Brother thermal sleeve label
4. Use `dt_collection` to compare local files against a Discogs collection export and update stale metadata

---

## Repository Layout

```
dt_app             Menu-bar app (rumps): runs dt_server, Settings, login item, CLI tools
dt_server          Flask HTTP bridge (localhost:5679) for the browser extensions
settings.html      dt_server's settings page (Discogs, Beatport, printer)
dt_process         Audio processing pipeline (split → normalise → convert → tag)
dt_label           Label renderer + printer
dt_collection      Collection scanner and metadata update tool

app_core.py           dt_app's logic, free of AppKit (supervisor, login item, CLI links, updates)
client_interface.py   Discogs API wrapper (OAuth, release/track objects)
beatport.py           Beatport BPM lookup (matching, caching, BPM analysis)
database.py           Discogs response cache (SQLite + pickle)
libtags.py            Audio tag I/O (Mutagen — ID3, MP4, FLAC)
wavfile.py            WAV reader with region/loop support (Reaper smpl chunk)
util.py               Shared helpers (paths, file discovery, collection CSV)

ext/shared/           WebExtension sources shared by both browsers
ext/firefox/          Firefox manifest.json (MV2)
ext/chrome/           Chrome manifest.json (MV3)
build_ext.sh          Assembles firefox-ext/ and chrome-ext/ (both gitignored)
tests/                pytest suite (one file per module)
install_server.sh     macOS launchd plist installer for dt_server
sign_extension.sh     AMO signing for the Firefox build
publish_chrome.sh     Chrome Web Store upload/publish (unlisted)
prepare_chrome.sh     Chrome Web Store first upload: zip, store images, listing text, API sign-in
docs/                 Chrome Web Store setup guide
requirements.txt      Python dependencies
Brewfile              Homebrew dependencies (`brew bundle`)
models/               TempoCNN as ONNX, with its AGPL licence, provenance and rebuild script
packaging/            DiscogsTool.app + DMG build: pins, locks, launcher, self-test
```

All entry-point scripts have no `.py` extension. Tests load them via `importlib.machinery.SourceFileLoader`.

---

## Architecture

### dt_server ↔ browser extension

The extension ships for Firefox and Chrome from one set of sources. Everything except `manifest.json` is shared: `background.js` reconciles the two runtimes itself (`browser` vs `chrome`, `browserAction` vs `action`, `menus` vs `contextMenus`). Run `./build_ext.sh` to assemble `firefox-ext/` and `chrome-ext/`; both are generated and gitignored, so **edit `ext/`, never the build output**. `sign_extension.sh` builds before signing.

Chrome requires MV3, which makes the background script a service worker that Chrome terminates after ~30 s idle — so the 1 s `setInterval` badge poll cannot survive there, and `chrome.alarms` has a 60 s floor. The badge is therefore refreshed at the moments that matter (job queued, popup opened, worker woken) with a 1-minute alarm as a backstop; the popup polls at 500 ms whenever it is open, which is when anyone is actually watching. Firefox keeps the 1 s interval, since an MV2 background page persists.

CORS on dt_server echoes back only `moz-extension://` and `chrome-extension://` origins — never a wildcard, and never an `http(s)` origin, since the server binds to localhost where any visited page could otherwise reach it.

**Every route refuses a `Host` that isn't `localhost`, `127.0.0.1` or `[::1]`** (any port). Binding to 127.0.0.1 doesn't stop DNS rebinding: a page on evil.example can point its own name at 127.0.0.1 and read the responses as same-origin, but its requests still say `Host: evil.example`.

### Settings page

`GET /settings?token=…` serves `settings.html`; its script calls `/api/settings` (state) and POSTs to `/api/settings/discogs/begin`, `…/discogs/complete`, `…/beatport` and `…/printer`. They change credentials and the printer, and any web page can send requests to localhost, so `_guard_settings` requires, on every settings route:

- **the per-launch token**, as `?token=` for the page and the `X-DT-Settings-Token` header for the API (never a query parameter there). `main()` takes it from `DT_SETTINGS_TOKEN` (the menu app supplies its own) or makes one, and writes the address to `~/.discogstool/settings_url`, mode 0600. It is never printed: under launchd stdout is `server.log`, which other users may read. Without `main()` (the tests) the token is empty and nothing matches;
- **no foreign `Origin`**: a request carrying one other than `http://<its own Host>` is refused, the extensions' included;
- **JSON for POSTs**, which a plain HTML form can't send.

The extension CORS allowance skips these routes. Responses are `no-store` and `Referrer-Policy: no-referrer` (the token is in the page's address, and the page links out to Discogs). The page's CSP is `default-src 'none'` with a per-response nonce for its one inline script and style, plus `frame-ancestors 'none'`. Its script sets text only through `textContent`.

The API never returns the Beatport password (`credential_status()`), or the Discogs request secret: the pending sign-in stays on the server, is single-use and expires after `_DISCOGS_PENDING_TTL_S`. The server passes on only a sign-in link under `https://www.discogs.com/`. Printer settings are saved by running `dt_label --printer= --model= --label-profile=`, so `label_config` has one writer. The choices come from `dt_label --list-profiles --json`, and the address must match `_PRINTER_URL` in full (`fullmatch`: tcp, usb or file, nothing that could add a line to `label_config`; `match` let a trailing newline through, since `$` matches before one). `tests/test_dt_server.py` covers each rule. Removing any one of them fails a test.

The extension popup calls `http://localhost:5679/status` (health) and `POST /print` (release_id, profile, preview, split, discs). The server delegates to `dt_label` as a subprocess, serves preview PNGs from a temp dir, and reports Discogs/Beatport credential status in the `/status` response. The popup footer displays two connection dots: Discogs and Beatport. (An Anthropic dot went with the LLM features, below.) `tests/test_dt_server.py` pins the `/status` service key set. Under them is `Extension 2.8 · DiscogsTool 0.1.2`: the extension's from `runtime.getManifest()`, the app's from `/status`'s `app_version` (`app_core.APP_VERSION`). `/status`'s `version` has always been `"1.0"` and means nothing; a server without `app_version` is shown as "0.1.1 or older".

**Popup settings are split by lifetime.** The port persists in `storage.local`; the three option checkboxes (split by disc, hide BPM, preview only) do not. They start cleared each time the popup opens and `clearOptions()` resets them — along with the discs field — once a real print is enqueued. A preview deliberately does *not* clear them, because previews come in runs and re-ticking the same boxes to re-render the same label is worse than the risk it avoids. This also means `background.js`'s context-menu handler has nothing to inherit: it always sends a plain print (`preview: false, split: false, hide_bpm: false`).

### Menu-bar app (dt_app)

`dt_app` is the app's main program: a `rumps` menu (macOS only; `requirements.txt` installs it only on darwin) over `app_core.py`, which holds every decision that can be made without AppKit and is what `tests/test_app_core.py` tests. `tests/test_dt_app.py` builds the menu with `start=False` and drives the callbacks with `rumps.alert` and `open` patched.

- **`ServerSupervisor`** runs `dt_server` as a child process, with output appended to `~/Library/Logs/DiscogsTool/server.log`. A crash is restarted; `MAX_RESTARTS` crashes within `RESTART_WINDOW_S` and it gives up, and the menu says so, rather than spinning. It makes the settings token and passes it as `DT_SETTINGS_TOKEN`, so Settings… opens the tokened page directly.
- **`DT_PARENT_PID`**: `dt_server` started by the app exits when its parent is gone (`_watch_parent`), so a crashed or killed app never leaves a server holding the port.
- **AppKit stays on the main thread.** Status polls (every 30 s, `/status`) and update checks run on worker threads and post results to `_inbox`, which the 3 s supervision timer drains.
- **The old `install_server.sh` agent** (`com.discogstool.server`) runs a source checkout's `dt_server` on the same port. At launch the app offers to remove it (`launchctl bootout` + delete the plist); settings and caches are kept. If the port is still taken it reports that instead of fighting for it.
- **Start at Login** writes `~/Library/LaunchAgents/com.discogstool.app.plist`, which runs `open -a <app>`, with no `KeepAlive`, so quitting stays quit.
- **Install Command-Line Tools** links `dt_label`, `dt_process`, `dt_collection` and `dt_bpm` to the app's launcher, which dispatches on the name it was run by. It goes to `/usr/local/bin` through an administrator prompt (`admin_link_command`, paths shell- and AppleScript-quoted), or to `~/.local/bin` if that is declined. It replaces links to any DiscogsTool launcher, but never someone else's file or link (such as one into a source checkout), and lists those as conflicts.
- **About DiscogsTool…** shows the version and, in the bundle, opens `Resources/licenses/NOTICES.txt`.
- **Check for Updates** reads GitHub's latest release for `GITHUB_REPO` (public) and compares plain `vX.Y.Z` tags with `APP_VERSION`; drafts and pre-releases are ignored. It only opens the release page; nothing installs itself.
- **Start at Login** and **Install Command-Line Tools** need `DT_APP_BUNDLE`, which the bundle's launcher sets. Run from a checkout (`.venv/bin/python dt_app --port 5691`), they are disabled.

`/status` reports an unconfigured Beatport as an error whose message suggests `beatport.py --setup`. The menu shows it as a neutral "Beatport not set up", since that hint means nothing to an app user.

### Job queue and progress reporting

`POST /print` **enqueues** and returns immediately with `{job_id, queued}`; a single worker thread drains the queue so jobs never race at the printer. Preview stays synchronous because its response carries the PNG URLs.

Because printing is async, errors no longer ride back on the `/print` response — they live on the job record. A failed job does **not** halt the queue; it is retained with its error so the UI can show it.

**The popup's status line is derived from `/progress`, never captured from the `POST /print` response.** Writing it at POST time produced a line frozen on "Queued." while the label was already printing. `describeJob()` in popup.js is the single place that decides the text; `holdStatus` is the only override, reserved for terminal messages (preview opened, request failed) that must outlive job state. A finished job clears from the panel after `RECENT_GRACE_S`, so reopening the popup later doesn't look like work is still in flight.

`tests/js/popup_harness.js` stubs `document` plus the extension API, evaluates the real popup.js, and asserts the status text across job states, the failures panel and the version line. `tests/test_extensions.py` runs it under **both** the `browser` and `chrome` namespaces, and also pins manifest consistency (versions in step, MV2 vs MV3 keys, no host permissions beyond localhost).

`GET /progress` returns the running job, queued jobs, `depth`, and `failures`. `POST /jobs/clear` drops finished/failed history. The popup polls `/progress` every 500 ms while open; `background.js` polls once per second only while work is outstanding, driving the toolbar badge (queue depth in orange, failure count in red, each with a tooltip saying which).

**The badge's two old bugs**, both pinned by `tests/js/background_harness.js` (a fetch whose replies the test releases in any order, run under both namespaces):

- **A stale count.** Polls are 1 s apart with a 2 s timeout, so replies overlap and can arrive out of order: an older "2 queued" landed after the "0" that cleared the badge and stopped polling, and the 2 stayed. Each poll is numbered and a reply older than one already applied is dropped (not every overtaken reply: on a slow server that would drop them all). Also, a refresh not started by `pollUntilIdle` (startup, popup opened) used to show a count without polling, so any reply with `depth > 0` now starts polling.
- **A red count nothing cleared.** dt_server keeps failed jobs until 20 newer ones push them out, and the popup shows a finished job for only `RECENT_GRACE_S`, so the badge could say "2" for days with nothing in the popup to explain it. The popup now lists them (`#failures`) with **Dismiss**, which posts `/jobs/clear` (existing since before 0.1.0, so it works with any server) and sends `refresh-badge`.

**Progress protocol.** `dt_label --progress` writes JSON lines to stdout prefixed with `@@DTP@@ `; `_run_dt_label` streams these via `Popen` and folds them into the job with `_apply_event`. Non-progress output is accumulated and used as the error message if the process exits non-zero. Keeping events on stdout (rather than a side channel) means `dt_label --progress` is directly debuggable from a terminal.

Stages, in display order: `lookup`, `samples`, `bpm`, `render`, `print`. Event states are `start`, `progress` (with `done`/`total`), `done`, `skip`, and `error`. `dt_label.STAGES` and `dt_server.STAGES` must stay in sync.

The `samples` and `bpm` stages come from a callback threaded through `BeatportMatcher.find_bpms(progress=…)` into `_verify_bpms`, which counts only tracks that actually need work — a fully cached release reports nothing and skips the (slow) essentia import entirely, unless it has stored blanks TempoCNN hasn't seen yet.

### Printing

`_send_raster()` opens a TCP connection, writes the raster, and returns. There is **no completion readback**: brother_ql's `helpers.send()` declines to wait on the network backend, and although the backend does expose `_read()`, the QL-1110NWB was probed for 10 s on port 9100 and returned zero bytes. It does not report status over the network. "Sent to printer" is therefore the last observable step, and the stage list ends there.

An earlier revision implemented full status-packet readback (`_send_and_await`, `_status_frames`, `probe_printer`, `--probe-printer`). It is in git history if a future printer needs re-evaluating. Two traps it documented are worth remembering before reviving it:

- `interpret_response` raises **`NameError`** — not `ValueError` — for a short buffer or bad header. brother_ql's own handler catches `ValueError`, so it is dead code; an uncaught `NameError` killed the print job *after* the label had printed.
- Status packets are exactly 32 bytes, but TCP may split one across reads or coalesce several. Framing must buffer rather than assume one `recv()` is one packet.

**Timeouts.** `_SEND_TIMEOUT` (default 300 s) is not a network-latency budget — it is *how long the printer may take to accept a whole label*. A QL printer buffers raster and drains it as it physically prints, so TCP backpressure keeps the write blocked for roughly as long as printing takes. brother_ql's network backend hardcodes 10 s in its own `_write()`, which is shorter than a long continuous label, so a queued batch would time out partway through. That is why `_send_raster()` drives the socket directly instead of going through `BrotherQLBackendNetwork` — the backend exists only to wrap connect+sendall and offers no way to override that 10 s. Both `connect_timeout` and `send_timeout` are overridable in `label_config`.

A completed `sendall` also paces the queue: it returns only once the printer has taken the whole label. `dt_server` additionally waits `_INTER_JOB_SETTLE_S` between print jobs, because acceptance still isn't the same as the paper having stopped.

**Retry and recovery.** A `sendall()` timeout leaves the printer holding a half-received job; anything sent next — the following queued label, or a manual reprint — is read as the missing raster and printed as static. So `print_label` never retries a mid-transfer failure (see `_partially_written`), and instead sends `_RESET_SEQUENCE` (200 nulls + `ESC @`, the same preamble `convert()` prepends) to flush the printer's command buffer. Nulls are no-ops in command mode and blank filler mid-raster, so the worst case is a short blank feed rather than a sheet of static. It is best-effort — nothing is acknowledged over 9100 — and the error message says whether the flush got through.

### dt_process pipeline

File patterns:
- `[r12345678].wav` — multi-track, regions parsed from WAV `smpl`/`cue` chunks
- `12345678A1.flac` — single pre-split track

Pipeline per track (multiprocessing.Pool, one worker per CPU):
1. Split WAV at region markers
2. Fetch DiscogsRelease (cached 7 days in `~/.discogstool/discogs.db`)
3. Peak normalisation: `normalize -q -T 1.5 --peak` scales the track so its loudest sample is at full scale (skipped if the change is under 1.5 dB)
4. Convert → 44.1 kHz / 16-bit AIFF or ALAC; embed artwork + tags; rename

Output filename: `{ARTIST} - {TITLE} {TRACK_NUM} [{LABEL}].{ext}`

**Peak normalisation is the only mode.** From 8a627c4 (2026-01-01) to 2026-12-10 the default was two-pass EBU R128 loudnorm (−14 LUFS, −1 dBTP), with peak mode behind `--legacy-normalize`. It didn't work in practice and was reverted, flag included. It had also been broken since 7f7413c: that commit fell back to peak mode whenever loudnorm's first pass reported `normalization_type: dynamic`, which the first pass always does, so every track went to `normalize` anyway. `TestProcessWavFile` pins that no ffmpeg audio filter runs. `normalize` is therefore a required dependency.

Two `normalize` 0.7.7 traps:

- It **exits 0 when it can't read a file**, printing "this is not a PCM WAV file". `normalize_peak()` therefore treats any output under `-q` (which prints only errors) as a failure. Before that, a failed track was encoded un-normalised without a word.
- It **can't read WAVE_FORMAT_EXTENSIBLE** headers, which `flac -d` writes for 24-bit audio and ffmpeg's WAV muxer for 24-bit or > 48 kHz. So `decode_flac()` has ffmpeg emit raw PCM and writes the header with `wave`, which is always plain PCM, as `wavfile.write` is for split Reaper sides. Pre-split FLACs above 16-bit/48 kHz had never been normalised before this.

### Beatport BPM lookup

`BeatportMatcher().find_bpms(discogs_release)` returns `{track_idx: {"bpm": int, "duration_ms": int}}`.

Two matchers tried in order:
1. **CatnoMatcher** — searches `<catno> <artist>`, scores by `_catno_similarity` + `_title_similarity`
2. **TitleMatcher** — searches `<title> <artist>`, same scoring

There used to be a third, `AnthropicMatcher`, which sent up to 10 candidates to Claude Haiku. It was removed on 2026-12-10, along with every other LLM feature (see "Removed features"). Matches it made earlier remain in the `matches` cache.

Year handling: beyond 3-year difference → hard reject. Within 3 years → multiply score by `0.85 ** year_diff`. This reflects digital releases appearing on Beatport later than vinyl Discogs dates.

Catno normalisation strips: Unicode combining marks, zero-width spaces (Cf category), spaces, hyphens, and trailing format suffixes after a digit (`D`, `LP`, `EP`, `CD`). So `BLKRTZ050D`, `BLKRTZ050LP`, and `BLKRTZ050` all normalise to `BLKRTZ050`.

**Track matching** (`_match_tracks`, once a release is matched) pairs each Discogs track with **at most one** Beatport track. It used to match each Discogs track independently, so one Beatport track could serve several. On r38114823 (*False LP A*, 16 "Untitled" tracks) Beatport tracks 01–04 went to every side, and 32 vinyl tracks across the collection printed another track's BPM. The rules:

1. Every Discogs × Beatport pair is scored by title, and pairs are taken best-first, one-to-one, above `TRACK_MIN_SCORE`. Ties (equal to 0.01) go to the closest **duration**, then keep **tracklist order**. Position *distance* misleads when one side splits a track: r27795390 lists "Immolare" as three.
2. The Discogs title used is the **raw** one, not `getTitle()`'s synthesised "{release title} {position}". That string was ~92% similar to every Beatport title sharing the release name.
   - A bare "Untitled" becomes `"untitled {position}"`, which meets Beatport's "Untitled A1" style. It matches by title only if one Beatport track clearly scores best, since the shared word alone scores ~0.86 against any "Untitled N".
   - A title used twice on a release gets its Remix / Edited By credit names appended (r1500177: two "Violencia" → the Kalon and Function mixes).
3. Leftover bare-"Untitled" tracks are paired with leftover Beatport tracks **in order, only when the counts are equal** and known durations agree within `UNTITLED_ORDER_MAX_GAP_S`. Otherwise they stay blank.
4. CD tracks of a vinyl+CD release (`DiscogsRelease.getCdTrackIndices()`) are ignored. They repeat vinyl titles and could take the vinyl track's match.
5. The coverage gate (fewer than `TRACK_COVERAGE_MIN` of tracks matched, with ≥ 4 tracks, rejects the release) now counts unique matches. That rejects r13593859, a one-track single matched to a ten-track album.

`_normalize_title` also maps Roman numerals `i`–`xii` to digits on both sides ("Part III" against "Part 3": 0.71 → 1.00). Track mapping is recomputed on every run; only the release match is cached.

**BPM decision**: After track matching, `_verify_bpms()` downloads each matched track's Beatport preview MP3 (`sample_url`) and runs Essentia's `RhythmExtractor2013(method='multifeature')` locally. `_choose_bpm(detected, confidence, declared, cnn_bpm, cnn_confidence)` is the one place the printed BPM is decided, and returns it with a human-readable reason. The per-track download → analyse → decide → store sequence is `_analyze_track()`, which both `_verify_bpms` and `dt_bpm`'s report call, so they can't disagree.

1. **A confident Essentia detection wins** (in range 40–250 and confidence ≥ `BPM_VERIFY_MIN_CONFIDENCE` = 2.5; `_accept_detected_bpm` is this gate alone). Beatport is not consulted, even when Essentia's figure is a multiple of it. These have proved accurate in practice.
2. **Otherwise Beatport's declared BPM is used, but only if Essentia agrees with it**: the same tempo, or one of the metrical errors beat trackers make (½, 2×, ⅔, 3⁄2; `BPM_AGREE_RATIOS`, within 3%). Two independent sources agreeing is the evidence. Beatport alone is never trusted, because commit `3f6eca2` (May 2026) dropped it for being wrong too often.
3. **Otherwise TempoCNN, if it is confident.** TempoCNN (`deepsquare-k16`, on ONNX Runtime) runs **only when steps 1–2 leave a blank**, so it never changes a BPM they would print. Its confidence is the fraction of its local (~12 s) estimates within 4% of its global one; ≥ `TEMPOCNN_MIN_CONFIDENCE` = 0.84, in range 40–250, prints.
4. **Otherwise no BPM.** A blank write zone beats a wrong number.

Why step 2 exists: Essentia is poor at breakbeats. On r38807421 (drum & bass, Beatport ~160) it heard 80 or 106.6 at low confidence, and 11 of 12 tracks printed nothing. Lowering the threshold instead would have printed mostly wrong numbers: the only two detections near 160 had the *lowest* confidence. Across the cache, step 2 fills 574 of 803 blanks. It also helps techno, where about a third of tracks were blank.

Why step 3 exists: Essentia leaves many tracks blank that it nearly gets right. On a seeded sample of 30 house/techno releases (2026-12-07), TempoCNN filled 25 of 57 blanks. Of those, librosa, Essentia's unconfident reading or Beatport agreed at the same tempo on 24, and two of them agreed on 18. The one probable miss was at exactly 0.84 (*You've Never Been to Konotop*: 120, where Essentia and librosa both heard ~162). On ambient/IDM releases it is weaker: half its fills there had only Essentia's low-confidence reading behind them. Beatport was no help as a referee: on these tracks it was often far off (83 for a 133).

**The TempoCNN model is in git, as ONNX** (`models/deepsquare-k16-3.onnx`, 4.8 MB), and runs on `onnxruntime` with plain `essentia`. Essentia's own `TempoCNN` needs `essentia-tensorflow`, and TensorFlow was ~460 MB of its ~510 MB install, too much to ship in an app for one second opinion. `_TempoCNN` reproduces Essentia's algorithm at its defaults:

- Essentia's own `TensorflowInputTempoCNN` computes the mel bands; plain essentia has it.
- They are cut into 256-frame patches every 128 frames, and the last partial patch is dropped.
- Each patch is standardised by its own mean and *population* standard deviation (`TensorNormalize`, axis 0).
- The patches are shaped (batch, 40, 256, 1), and the most common local tempo wins (`_tempocnn_majority`; a tie goes to the first seen).

Against essentia-tensorflow it matched on 110 previews, and all 70 readings then cached came out identical. `models/README.md` has the provenance, the licence (AGPLv3, from Essentia), and `convert_tempocnn.sh`. tf2onnx's output is **not byte-reproducible**: generated node names vary between runs, though the weights don't. So a rebuild means re-running `TestTempoCNNOnnx`, which holds the model to figures recorded from TensorFlow on a synthetic beat, and updating the SHA-256 in that README, which a test checks.

If essentia lacks `TensorflowInputTempoCNN`, `onnxruntime` won't import, or the model won't load, `_load_tempocnn` logs once and step 3 is skipped, so the label prints exactly what it did before TempoCNN. ONNX Runtime's log level is set to errors only, since dt_server merges dt_label's stderr into job error messages. `_Analyzers` loads essentia and the model lazily, at most once per run: a fully cached release never imports essentia, and a release Essentia decides alone never loads the model.

An earlier revision ran TempoCNN through essentia-tensorflow and downloaded the `.pb` into `~/.discogstool/models/`. It needed two workarounds: fd-2 redirection for TensorFlow's absl/MLIR notices, and muting ~1,300 `No network created…` warnings per call. Both went with TensorFlow. A leftover `~/.discogstool/models/deepsquare-k16-3.pb` is unused and can be deleted.

Results are cached permanently in `bpm_verified`, keyed by Beatport track ID. On a cache hit, `_cached_bpm()` **keeps a stored BPM** and re-decides only stored blanks from the cached measurement. That is how step 2 reaches tracks analysed before it existed, without re-downloading. Re-deciding everything would also rewrite the 152 rows analysed before the May change, whose stored BPM is Beatport's figure (34 would go blank, 19 shift by ~1 BPM), so that only happens on request with `--reverify`. CLI flags: `--no-verify` skips verification, `--reverify` ignores cached results and re-analyses.

TempoCNN readings live in the same row (`cnn_bpm`, `cnn_confidence`). NULL means TempoCNN was never consulted; 0.0/0.0 means an attempt that failed. A stored blank whose reading is NULL (`_needs_second_opinion`) is re-downloaded to run **TempoCNN only**, so the cache's existing blanks fill in as their releases are printed. This happens only when the model is available, so previews aren't fetched for nothing. If that download fails, the row is left untouched, so being offline once doesn't cost a track its second opinion for good. Two traps:

- **essentia must be imported before any download.** `_verify_bpms` does this eagerly, so a missing essentia raises `ImportError` (dt_label then prints without BPMs) instead of first fetching every preview.
- **`_analyze_track` calls `tools.essentia()` outside its `try`.** A failed analysis is cached for good, so swallowing an `ImportError` there would leave those tracks blank even after essentia was installed.

`tests/conftest.py` makes TempoCNN unavailable for every test (`_no_tempocnn_by_default`), because a test ending in a blank would otherwise reach the real loader and download the model. Tests either patch `_load_tempocnn`/`_detect_tempocnn` or are marked `tempocnn_loader`.

### DiscogsRelease / DiscogsTrack

`DiscogsRelease(release_id)` is lazy — data is fetched on first access and pickled into `discogs.db`. `DiscogsTrack` wraps a 0-based index into the release tracklist. Both are used throughout `dt_process`, `dt_label`, and `beatport.py`.

---

## Data Storage

| File | Format | Purpose |
|------|--------|---------|
| `~/.discogstool/discogs_auth` | `TOKEN\|SECRET` | Discogs OAuth tokens |
| `~/.discogstool/beatport_auth.json` | JSON | Beatport credentials |
| `~/.discogstool/discogs.db` | SQLite | Discogs release cache (7-day TTL, pickled) |
| `~/.discogstool/beatport.db` | SQLite | Beatport release cache + match/nomatch + bpm_verified |
| `~/.discogstool/beatport.log` | Rotating text | Debug log for every Beatport matching decision |
| `~/.discogstool/label_config` | `key=value` | Printer address, model, default profile |

### beatport_auth.json keys

```json
{
  "username": "...",
  "password": "...",
  "access_token": "...",
  "refresh_token": "...",
  "expires_at": 1234567890.0
}
```

Older files may still hold `anthropic_api_key`/`anthropic_model`; nothing reads them now.

### beatport.db tables

- `release_cache` — Beatport release JSON, 90-day TTL, keyed by Beatport release ID
- `matches` — confirmed Discogs→Beatport ID mappings, permanent
- `nomatches` — releases with no Beatport match, retried after 30 days
- `bpm_verified` — Essentia measurements (detected BPM, confidence, Beatport's declared BPM), TempoCNN's reading when consulted (`cnn_bpm`, `cnn_confidence`; added by `_add_tempocnn_columns`), and the decision taken, keyed by Beatport track ID, permanent (use `--reverify` to re-analyze)

---

## External APIs

| API | Auth | Notes |
|-----|------|-------|
| Discogs | OAuth (consumer key hardcoded, user tokens in `discogs_auth`) | Rate-limited manually (1.1s delay) |
| Beatport v4 | Username/password → OAuth access token (auto-refreshed) | Client ID scraped from `api.beatport.com/v4/docs/` HTML |

---


### Test conventions worth keeping

**Assert on output, not absence of exceptions.** The label tests render to a canvas and check pixels (`_ink()` counts non-white pixels; `_bpm_zone()`/`_qr_zone()` crop the regions of interest). Two tests previously called `render_label` and asserted nothing — they were named as if they verified BPM and artist rendering but would have passed with that drawing removed entirely. That blind spot is why a QR printing over the track listing survived three fixes.

**libtags tests use real files, not mocked mutagen.** `mutagen.File()` tags a generated WAV with genuine ID3 frames (`_WaveID3` subclasses `ID3`), so `AudioFile` round-trips are tested against the real library. `rename_file(dryrun=True)` returns the computed destination without touching the filesystem, making the naming logic directly testable.

**Characterization before refactor.** `tests/test_config_parsing.py` was written by *running* the pre-refactor parser against edge cases and recording what it did, then asserting every caller still matches. Prefer that to reading the code and writing what it looks like it should do.

## Running Tests

```bash
pytest tests/              # full suite
pytest tests/ -x -v        # stop on first failure, verbose
pytest tests/test_beatport.py  # single module
```

**Python 3.9 is the floor.** The project venv may be a newer Homebrew Python, but a stock Mac's `python3 -m venv .venv` (the README setup, and what `install_server.sh` expects) gives the system 3.9. Before the fix, 9 of 15 test modules failed to import there while the 3.13 suite was green. In practice that means:

- `from __future__ import annotations` in **every** module, entry script and test file. Without it, `str | None` in an annotation is evaluated and raises on 3.9 (`libtags.py` was the case).
- Type aliases built at runtime use `typing.Union`, not `A | B` (`WavData`, `JsonValue`). The same goes for `isinstance(x, A | B)`.
- No 3.10+ `typing` names (`TypeAlias`, `ParamSpec`, `Self`…), `match`, `zip(strict=)`, `itertools.pairwise`, `hashlib.file_digest`, `tomllib`.

`tests/test_py39_compat.py` enforces these statically on any Python, and `pyrightconfig.json` targets 3.9. Neither replaces running the suite under 3.9:

```bash
/usr/bin/python3 -m venv /tmp/dt39 && /tmp/dt39/bin/pip install -r requirements.txt pytest
/tmp/dt39/bin/python -m pytest tests/
```

On 3.9 urllib3 warns that the system `ssl` is LibreSSL 2.8.3. It is harmless: HTTPS to Discogs and Beatport works. `requirements.txt` installs `standard-imghdr` only on 3.13+, because `imghdr` is still in the 3.9 standard library.

Tests must be run from a directory _above_ the project root (or with the project on `sys.path`) because the entry-point scripts have no `.py` extension. The `conftest.py` handles `sys.path` setup.

All external APIs (Discogs, Beatport, ffmpeg, printer) are mocked. Tests use in-memory SQLite (`:memory:`) for cache tests. No network calls in the test suite.

That rule is enforced. `conftest.py`'s autouse `_no_network` patches `socket.getaddrinfo` and `socket.socket.connect`/`connect_ex`, so any non-loopback lookup or connection raises `NetworkBlocked`, whichever client made it. Lookups are blocked too, so a leak fails before a packet leaves the machine. `NetworkBlocked` is deliberately not an `OSError`. But much of the app catches *every* `Exception` around downloads, so raising alone isn't enough: each attempt is also recorded in `conftest.network_attempts`, and the test fails at teardown even if the code under test swallowed the error. Tests marked `integration` are exempt. Before the guard, a reordering during the TempoCNN work made `test_no_essentia_raises` fetch a real Beatport URL and the suite stayed green.

`conftest.py` points `HOME` at a throwaway directory for the whole session, before any test module loads, so nothing in the suite can reach the real `~/.discogstool`. Without it, the first `BeatportMatcher()` a test built attached a file handler to the real `beatport.log`, and every run appended test-fixture lines ("Discogs release 12345 (Test Artist - Test EP)") to the log used for debugging real matches. `TestSuiteIsolation` in `test_util.py` guards it.

---

## Development

### Setting dt_label config

`--printer`, `--model`, and `--label-profile` persist to `~/.discogstool/label_config` and can be used without a release ID, which saves and exits:

```bash
./dt_label --find-printers       # label printers on the network, with the command to save each
./dt_label --printer tcp://brn94ddf8a9c192.local:9100
./dt_label --model QL-1110NWB --label-profile dk22243
```

**Finding printers.** A network QL printer advertises raw printing (port 9100, what `_send_raster` speaks) over Bonjour as `_pdl-datastream._tcp`, under the name System Settings shows for it. `find_label_printers()` asks `ippfind` (CUPS, part of macOS) to browse and resolve for 2 s; `dns-sd` would do it too but never exits. Only names containing a brother_ql model identifier are kept (longest first, starting a word, checked in the service name and then its `ty` record), because a label raster sent to a laser prints pages of garbage. The Settings page lists them by name through `GET /api/settings/printers`, which runs `dt_label --find-printers --json` and offers only entries the save route would accept, with "Other address…" for anything not found. Printing itself does not go through macOS's queue: that is AirPrint, which would rescale the label and cut it its own way.

Config is loaded and saved *before* the release-argument validation runs, so a config-only invocation isn't rejected for lacking a release ID. Keys merge — setting one leaves the others intact.

### Running dt_server manually
```bash
python3 dt_server                # defaults to port 5679
python3 dt_server --port 5680
```

### Installing as macOS login agent
```bash
./install_server.sh              # installs launchd plist, starts on login
./install_server.sh --unload     # removes it
launchctl kickstart -k gui/$(id -u)/com.discogstool.server  # restart
```

### Browser extensions

```bash
./build_ext.sh              # both
./build_ext.sh chrome       # one
```

- Firefox dev: `about:debugging` → Load Temporary Add-on → `firefox-ext/manifest.json`
- Firefox prod: `./sign_extension.sh` (builds first; needs npm + AMO credentials in `~/.discogstool/amo_auth`)
- Chrome dev: `chrome://extensions` → Developer mode → Load unpacked → `chrome-ext/`
- Chrome prod: `./publish_chrome.sh` (builds, zips, uploads, submits for review)

Chrome has no equivalent of AMO's unlisted signing — Linux is the only platform where Chrome installs extensions hosted outside the Web Store — so on macOS an **unlisted Web Store item** is the only route to a signed, auto-updating extension. Unlisted is not a review exemption: Public, Unlisted and Private all go through the same review.

The item must be created by hand once, because the API can neither create an item nor set its listing; see `docs/chrome-webstore-setup.md`. `./prepare_chrome.sh` (`ext/chrome_store.py`) makes everything that takes in `dist/chrome-store/`: the zip, the store icon, two screenshots, both promo tiles and `listing.md` (every field, the privacy answers, a justification per permission). `TestPermissions` fails if the manifest gains or drops a permission without `PERMISSIONS` following, or gains a non-localhost host, which would make the "contacts no other server" answers false.

- **Screenshots are real renders.** Headless Chrome (throwaway profile, background networking off) draws the built `popup.html` with `stub.js` loaded first, standing in for the extension APIs and dt_server, so the popup shows a print in progress. Beside it is a label `dt_label` draws from `SAMPLE_RELEASE`, a fictional release, so no real record is shown with BPMs nobody measured. A caption that doesn't fit stops the script rather than being clipped.
- **`--credentials` replaces the OAuth Playground.** It needs a *Desktop app* client (a Web application client can't redirect to a loopback port; the JSON's `installed` key tells them apart). It signs in with PKCE and a `state` check on a `127.0.0.1` port, saves `cws_auth` 0600 before writing, merging with what's there, and checks the API can read the item. This path follows Google's installed-app flow, not the Web Store guide's Playground recipe.

The other trap: the API refuses to publish after a manual visibility change until you have published once with that visibility, so the first publish (as unlisted) is by hand.

`sign_extension.sh` and `publish_chrome.sh` both run `build_ext.sh` first, so a source change cannot be left out of a release. Credentials live in `~/.discogstool/amo_auth` and `~/.discogstool/cws_auth` (mode 600).

**Important**: The `version` field in `ext/firefox/manifest.json` (and `ext/chrome/manifest.json`, which a test asserts stays in step) **must be incremented** whenever any extension file is changed (anything under `ext/`). AMO rejects re-signing with an already-used version number, so `sign_extension.sh` will fail with an error if you forget to bump it.

### Building the app (packaging/)

```bash
packaging/build_app.sh            # build/DiscogsTool.app, self-test, dist/DiscogsTool-<version>.dmg
packaging/build_app.sh --no-dmg   # app and self-test only
packaging/lock_requirements.sh    # after editing requirements.txt
```

It needs only the Command Line Tools on an Apple Silicon Mac. The app is for **arm64, macOS 15+**, and **ad-hoc signed** (no Developer account): recipients approve it once with Open Anyway. Version: `app_core.APP_VERSION`.

- **Everything downloaded is pinned.** `pins.sh` holds the URL and SHA-256 of python-build-standalone (CPython 3.13), ffmpeg, normalize and fribidi, each checked against a second source when pinned. `fetch.sh` refuses a mismatch. Packages install from `requirements-app.lock` with `--require-hashes`, wheels only, except rumps and packbits, which publish only sdists: they build against the setuptools in `requirements-build.lock` without build isolation, so no unpinned backend is fetched. `tests/test_packaging.py` fails if `requirements.txt` gains something the lock lacks.
- **A real Python, not a freezer.** The scripts run unchanged on `Resources/python/bin/python3`, so `sys.executable dt_label`, spawn-mode multiprocessing and extension-less scripts all work.
- **The launcher** (`launcher.c`, `Contents/MacOS/DiscogsTool`) dispatches on its name: `dt_label` etc. (the CLI symlinks) exec python3 on that script, `--selftest` runs `packaging/selftest.py`, and anything else is the menu app. The menu app **embeds** Python (`PyConfig`, `Py_RunMain`) instead of exec'ing it, because macOS takes an app's identity from its executable's location: an exec'd python3 got a Dock icon and Python's name and icon in alerts. `config.executable` is still python3, so subprocesses are unaffected. It sets `PATH` (`Resources/bin` first), `DYLD_FALLBACK_LIBRARY_PATH` (`Frameworks`, for Pillow's Raqm; reaches child processes, which is where labels are drawn), `DT_APP_BUNDLE`, `PYTHONNOUSERSITE`, `PYTHONDONTWRITEBYTECODE`, and clears `PYTHONHOME`/`PYTHONPATH`/`PYTHONSTARTUP`. `TestLauncher` keeps its tool list equal to `app_core.CLI_TOOLS`.
- **ffmpeg is built from source, LGPL, with `--disable-everything`** plus exactly what `dt_process` and the self-test use (`FF_*` in `build_app.sh`): 2.2 MB, system frameworks only. Its output matched Homebrew's ffmpeg sample for sample on every `dt_process` command. **configure silently ignores a component name it doesn't know**: the raw PCM muxers are `pcm_s24le`, not `s24le`, and the first build lacked them without a word. The script now checks every name against `configure --list-*`, and `TestFfmpegRecipe` ties the lists to `FORMAT_CONFIG` and `_flac_wav_codec`.
- **normalize** is built without libmad or audiofile (it only ever gets WAV). **fribidi** is built as a dylib (library only: its man pages need c2man; `PKG_CONFIG=/usr/bin/true` because configure insists on pkg-config just to install a `.pc`).
- **The builder's environment is cleared** (`CFLAGS`, `LDFLAGS`, `PIP_*`…): a `node@18` `LDFLAGS` from a shell profile reached the first trial build.
- **Trimmed:** Tcl/Tk, the stdlib tests, IDLE, pip, headers, numpy's tests, and essentia's Python 2 leftovers (`extractor/`, `weka/`), which no Python 3 can import and which broke `compileall`. Universal binaries are thinned to arm64. Bytecode is precompiled (`unchecked-hash`) because the app must not write into its signed bundle.
- **Signing:** every Mach-O deepest-first, then the bundle, `codesign -s -`. Not hardened, which is what lets the DYLD variable through.
- **The self-test** runs in a throwaway HOME with HTTP(S) proxied to a closed port. It checks the bundle's own ffmpeg/normalize are found, the libraries load (essentia's TempoCNN input, the ONNX model, Raqm, rumps), `dt_process`'s own functions normalise/encode/decode a 24-bit FLAC, and a real `dt_label --preview` subprocess draws a label with Devanagari in it. Then `codesign --verify` proves it left the bundle untouched. Removing libfribidi, either binary, the model, onnxruntime or rumps, or replacing ffmpeg, each fails it.

- **Licences:** `Resources/licenses/` holds the licence texts of everything native (FFmpeg, normalize and FriBiDi from their tarballs, and python-build-standalone's `licenses/` for what it links statically, OpenSSL included, which only its *full* archive carries, hence the second pinned download), plus `NOTICES.txt`, filled in from `packaging/NOTICES.txt` and the pins. The Python packages keep theirs in their `.dist-info` folders. **About DiscogsTool…** opens it. NOTICES promises the FFmpeg, normalize and FriBiDi tarballs are attached to each GitHub release: attach them (`packaging/.cache/`) when publishing.

- **Icons** come from `packaging/make_icons.py` (Pillow, `iconutil`, `tiffutil`), checked in: the extension's (`ext/shared/icons/`, the app's art rounded on transparency; from 48 px the tile is 96/128 with a faint glow, the store's rule for icons), `AppIcon.icns`, `VolumeIcon.icns` (the DMG's, via `.VolumeIcon.icns` plus the custom-icon Finder flag on a read-write image before compression) and `icons/menubar.tiff` (a black-on-transparent **template** with 1x and 2x images; `dt_app` shows it instead of "DT", falling back to the text if it's missing). **The app icon is opaque and fills its canvas.** macOS 26+ puts any app icon with transparency (the macOS 11 grid's margin, or only rounded corners: both tried) in a grey frame, as a pre-26 icon, and masks opaque full-bleed art to its own shape. The proper fix, an Icon Composer icon compiled by Xcode's `actool`, isn't possible with the Command Line Tools. The cost is a square icon on macOS 15. `TestIcons` pins the opacity: compositing with `paste()` had left the label's antialiased edge see-through, which was enough for the frame.

Sizes (0.1.0): app 252 MB (onnxruntime 85, essentia 46), DMG 65 MB.

### Removed features

All removed on 2026-12-10, unused for a long time and out of scope for the DMG app. They are in git history before that date:

- **`dt_find`**, which identified a record from a typed or spoken description with a Claude Haiku tool-use agent over Discogs search. Its local-LLM backend (OpenAI API to MLX/llama.cpp/vLLM) had already gone, and so had `beatport.py`'s Ollama `LLMMatcher`. Voice input had in fact never worked: it called `recognize_apple()`, which SpeechRecognition doesn't have.
- **`AnthropicMatcher`**, the Claude fallback after the catno and title matchers.
- **`util.resolve_anthropic_key()`**, the Anthropic status dot in the popup, and the `--setup` prompts for the key and model.

Leftover `~/.discogstool/find_config` files and Anthropic keys in `beatport_auth.json` are ignored.

### Signing in without a terminal

Both services can be set up in steps a web page can drive (the app's settings page will). The command-line flows are built on the same functions, and characterisation tests (`TestGetClientInstanceCharacterisation`, `TestSetupCredentialsCharacterisation`) pin that they behave as before.

- **Discogs:** `client_interface.begin_authorization()` returns a `PendingAuthorization` (the link to send the user to, plus the OAuth request token and secret). `complete_authorization(pending, code)` exchanges the code, saves the tokens and drops the cached client. Nothing is stored between the two, so the caller holds `pending`, and step 2 works on a freshly built client in another request. A rejected or empty code raises `ClientException`.
- **Beatport:** `update_credentials(username, password)` saves them (blank keeps the stored value, and the cached access token is dropped). `check_connection()` signs in and runs one search. `credential_status()` gives the username and whether a password is set, never the password.

Both credential files are made 0600 **before** anything is written (`os.open` with 0600, then `fchmod` for a file that already existed). `beatport._save_auth` used to write first and chmod after.

### Beatport credential setup
```bash
python3 beatport.py --setup      # interactive: username, password
python3 beatport.py --release 12345678          # test a lookup
python3 beatport.py --release 12345678 --force  # bypass nomatch cache
python3 beatport.py --release 12345678 --no-verify   # skip BPM verification
python3 beatport.py --release 12345678 --reverify    # re-analyze preview audio
python3 beatport.py --clear-match 12345678      # remove cached result
```

### System dependencies (macOS)

`Brewfile` lists them; `brew bundle` installs them, `brew bundle check` reports what's missing. Keep it, README's table and this list in step (`tests/test_brewfile.py` checks the first two).

- `ffmpeg` — FLAC decoding, audio encoding. It decodes pre-split `.flac` tracks in place of the `flac` binary, so the app bundle doesn't carry one. `decode_flac()` writes the intermediate WAV at the FLAC's own depth (ffmpeg's WAV default is 16-bit, which would truncate a 24-bit rip) and with a plain PCM header (see Peak normalisation above); `TestDecodeFlac` holds it byte-identical to `flac -d`, so it skips where `flac` isn't installed; the Brewfile keeps `flac` as an optional, tests-only line.
- `normalize` — peak normalisation (`normalize-audio` on Ubuntu)
- `fribidi` — lets Pillow shape complex scripts (see Font fallback)
- `node` — runs `tests/js/popup_harness.js`; npm installs `web-ext` for `sign_extension.sh`
- Brother QL driver — `pip install brother-ql-inventree` (for physical printing)

A Homebrew upgrade can strand one formula on another's old library: after `brew install ffmpeg` upgraded `llhttp`, `node` failed to load and every extension test errored until `brew upgrade node`. If node-based tests fail with a `dyld` error, that's the cause, not the code.

---

## Key Code Conventions

**Shared helpers in `util.py`**: `load_kv_config`/`save_kv_config` own the `key=value` dotfile format used by `label_config` — dt_label, dt_find (since removed) and dt_server previously each carried a byte-identical copy of the parser. Its quirks (last duplicate key wins, `#` only starts a comment at line start, split on first `=` only) are load-bearing for existing files and pinned by `tests/test_config_parsing.py`, which asserts every caller produces identical output.

**Module paths are resolved per call, not at import**: `util.datadir()` and `beatport.auth_file()`/`cache_file()`/`log_file()` are functions. `beatport.CACHE_FILE` was also a default argument (`db_path: str = CACHE_FILE`), which evaluates at import no matter how lazy the constant is. Historical attribute names still resolve via module `__getattr__`.

**`util.datadir()` is lazy**: `~/.discogstool` is resolved and created per call, not at import. It used to be a module constant, so importing `util` created a directory as a side effect and froze `$HOME` before any test could redirect it — patching `HOME` in a test had no effect and writes escaped to the real home directory. `util.datapath` still works via a module `__getattr__`. When testing config code, patch `util.userfile` or set `HOME`; both now work.

**Type annotations**: `from __future__ import annotations` everywhere. TypedDict used for all API response shapes. Not all modules are fully annotated.

**Error handling**: Custom exceptions (`ClientException`, `TagsException`, `ConversionException`, `BeatportError`). Network calls retry with backoff. Subprocess failures checked via `returncode`. Beatport failures degrade gracefully (label prints without BPM).

**Logging**: `beatport.py` uses a rotating file handler attached on first `BeatportMatcher()` instantiation. Other modules use minimal stdout + tqdm progress bars. Pass `-v` to CLI tools for `logging.DEBUG`.

**Multiprocessing**: `dt_process` uses `multiprocessing.Pool` with spawn context. Workers receive config via `worker_init` + globals (not inheritance). `db_lock` (multiprocessing.Lock) protects SQLite writes.

**Lazy loading**: `DiscogsRelease.getData()` fetches from API on first call, caches in SQLite. Subsequent calls return the cached pickle.

**Comment tag encoding**: `libtags.py` encodes release metadata in the audio comment field as `{LABEL} [{CATNO}] Discogs: {RELEASE_ID}`, which is regex-extracted on re-read to map files back to releases.

---

## Label Profiles

| Profile | Media | Canvas |
|---------|-------|--------|
| `dk22243` | Brother DK-22243 continuous 102mm | 1164 px wide, height measured from the content |

**Continuous stock only.** The DK-1247 die-cut profile (a fixed 1200×1822 canvas, titles and credits truncated to one line, a `max_tracks` cap, ruled lines filling the notes area) was dropped on 2026-12-17; it is in git history before then. A `label_config` still saying `profile=dk1247` falls back to `dk22243` with a warning (`_resolve_profile`), and `render_label` with no `height_px` measures its own canvas. The extension no longer chooses a profile (2.6), and `/print` passes none, so `dt_label` uses the saved one. Extension 2.3 still sends `profile: "dk1247"`, which is ignored; before, each print from the popup also overwrote the saved profile.

`_chunk_tracks()` packs tracks onto labels by **measured** height, using binary search over the probe (below). Each label fills up to 11.5" (≤3600 px hard limit). `--split` chunks each disc the same way, measuring the first chunk with its "Disc N of M" line. An oversized disc gets `disc2_cont1` etc., and a non-split continuation is `label_cont1`. `_` sorts after `.`, and dt_server lists previews in filename order, so each continuation opens after its first label (the non-split one used to be `cont1`, which opened first), and `_select_discs()` keeps continuations with their disc for `--discs`.

**CD tracks never print.** Discogs doesn't record which medium a track is on, so `DiscogsRelease.getCdTrackIndices()` goes by position (shared with Beatport track matching; `dt_label._cd_track_indices()` delegates to it). On a release whose formats include both Vinyl and CD (`getFormats()`), a track is a CD track if its position has no side letter (`1`, `12`) or starts with `CD` (`CD1`, `CD-1`, `CD1-1`). Those are the three styles across the collection's five vinyl+CD releases. `group_tracks_by_disc()` skips them, so normal and `--split` labels both leave them off, `--split` counts only vinyl discs ("Disc 1 of 3" on a 3×12"+CD box set), and `dt_label` prints `Leaving off N CD track(s)`. Before this, numeric CD tracks joined disc 1 with A/B, and `CD1` read as side "CD", which `side_to_disc()` put on disc 2 between sides C and D. The rule never fires without both formats, so vinyl-only (even with numeric positions) and CD-only releases are untouched. If it would leave no vinyl at all it drops nothing, because that means it misread the tracklist. CD tracks written with vinyl letters (`E1`) can't be told apart and stay. BPM lookup still sees every track; indices are unchanged.

### QR placement — height is measured, not predicted

The QR is anchored to the canvas bottom (`qr_top = H - M - _QR_SIZE`), so it lands correctly only if `H` accounts for everything above it.

`H` used to be *predicted* by a second implementation of the layout (`_continuous_height` + `_measure_wrap_extra_px`) that re-derived header, side-header and wrapped-line heights from constants. Keeping two implementations in agreement failed three separate times, always the same way: they disagreed about **what text gets laid out**, a longer string wrapped to a second line, the canvas came up short, and the QR printed over the tracks. The last instance was the Beatport `duration_ms` fallback — the renderer appended a duration the measurer knew nothing about, wrapping two titles on r4884361, 100 px short.

There is now one implementation. `render_label(..., probe=True)` runs the real header/track layout and returns the content-bottom `y` instead of an image; `_layout_height()` adds `_NOTES_GAP + _QR_SIZE + margin` to it. Clearance is therefore exactly `_NOTES_GAP` by construction, and the old safety buffer is gone (labels are ~50 px shorter).

Two invariants make the probe valid, both pinned by tests:

- Content layout never reads `H` — only the bottom-anchored QR does, and it doesn't run in probe mode. That is why a probe can use a 1 px scratch canvas: Pillow clips the draws and the arithmetic is unchanged.
- `_resolve_track_text()` is the single source of truth for a row's title text, and `_track_credits()` for its credit lines. Anything affecting row content belongs in one of those, so probe and render can't diverge. (`_track_credits()` runs inside `render_label`, which *is* the probe, so the two always see the same credits.)

`_position_column_width()` sizes the position column to the widest entry present rather than assuming a fixed 90 px. Most releases use short labels ("A1"), but continuous DJ mixes use timestamps ("14:03", ~97 px) and some sides are double letters ("AA1") — those used to overprint the title (r34333258). It is computed inside `render_label` so probe and render agree: the column feeds `TITLE_MAX_W`, which decides wrapping, which decides height.

`render_label()` still warns via `log.warning` if content crosses `qr_top`. That should now be unreachable; it is a tripwire, not a safety net.

### Header

Artist and release title both **wrap** (up to `_HEADER_MAX_LINES` = 3) rather than truncate with an ellipsis. The artist used to truncate while the title wrapped; across the collection 16 artists and 20 titles need two lines, and none need three. The font is chosen from the whole string *before* wrapping, so breaks are measured in the face that is drawn. The continuation header stays a single truncated line on purpose, since it is meant to be compact.

`_strip_disambig()` removes Discogs " (2)" suffixes before a ` / ` separator as well as at the end. Multi-artist strings come from `compileListData` joined with " / ", so "Caterina Barbieri (2) / … / Lucy (12)" used to keep the inner suffix. Truncation hid that; wrapping would not. Separators are left alone, because "Jonsson/Alter" is one duo's name.

### Credits

Labels print **only the credits Discogs lists under each track** — the track's own `extraartists`, via `DiscogsTrack.getTrackCredits()`. Release credits are never printed, not even ones scoped to particular tracks. An earlier version also printed release credits, with any credit covering every track hoisted into a line under the release title, but on real labels that line was mostly a producer's alias or real name ("Producer [Uncredited]: Brenton Smith" on Daze, r6628547). Credits now only ever appear under a track. A credit shared by every track repeats on each row (3 releases in the collection).

The data layer still resolves release credits for any other caller. `DiscogsTrack.getCredits()` merges track credits with release credits whose `tracks` field covers the track, and `DiscogsRelease.resolveTrackScope()` turns `tracks` into indices. It handles positions, `&`, `X to Y` ranges, bare sides (`"B"`), sides as range endpoints (`"A to B2"`), `"All …"` and `"All … except …"`, and ignores unresolvable tokens (`"C3 outro"`) rather than guessing.

`_track_credits(release, track)` decides what prints, and every rule came from a tally of roles across the 1000-release cache:

- **Roles** — `_CREDIT_RULES`: Remix, Edit, DJ Mix, Featuring, Vocals, Voice, Producer, Co-producer, Add. Production. Remix is by far the most common track credit. Excluded: pressing and packaging roles (Lacquer Cut By, Mastered By, Artwork), songwriting, "Mixed By" (a mix engineer, not a DJ mix), backing vocals, and `Edited By [Digital Editing]` (mastering, not a re-edit). Qualifiers are matched by rule, e.g. `Producer [Additional…]` → "Add. Production".
- **Already in the title → skipped.** 74% of Remix credits repeat the title ("Peels A Tangerine (Regis Remix)" + "Remix: Regis"). Matching is word-bounded and case-insensitive.
- **Own artist → skipped**, except version credits (`_VERSION_LABELS`: Remix, Edit, DJ Mix). "Producer: <the artist>" is noise, but an artist remixing their own track is what tells two versions apart.

Layout: `_credit_groups()` groups by role in `_CREDIT_ORDER`, and `wrap_credits()` breaks **between** groups, never inside one. The first render split "Add. Production:" from its name. Credits get up to 2 lines, with an ellipsis when groups are left over. Each line adds `_CREDIT_LINE_H` to the row, and the probe measures that like everything else.

`tests/conftest.py` has r3854655 as a shared fixture (`cheap_and_deep`), captured verbatim from the API: two remixes with identical titles that only their track credits tell apart, plus release credits (scoped and unscoped) that must not print. `make_release(data)` builds a real `DiscogsRelease` without the network, so credit tests exercise the genuine accessors rather than mocks.

### Font fallback

Labels default to Arial (macOS) / Liberation Sans (Linux), neither of which covers
non-Latin scripts. `_font_for(style, size, text)` therefore checks *actual glyph
coverage* rather than guessing from Unicode ranges: `_covers()` rasterises a
character and compares it against the face's `.notdef` box, probed with U+FFFE (a
permanent noncharacter no font may map). Coverage is size-independent, so it is
probed once at `_PROBE_SIZE` and cached per `(font path, char)`.

If the primary face is missing glyphs, `_FALLBACK_ORDER` (`cjk`, `devanagari`,
`thai`, `arabic`, `hebrew`, `unicode`) is walked and the first face covering the
**entire** string wins. Whole-string coverage matters because Pillow renders a run
in a single face — a fallback that fixes the Devanagari but drops the Latin is no
improvement. If nothing covers everything, the best face is used and a one-time
warning listing the offending codepoints goes to stderr.

Consequence: a track row containing non-Latin text renders entirely in the
fallback face, so that row's Latin text will not match Arial elsewhere on the label.

**Complex scripts need shaping, not just glyphs.** Devanagari reorders matras
(`ि` is stored after its consonant but renders before it) and forms conjuncts;
Arabic needs contextual joining; Hebrew runs right to left. Pillow does this only
through Raqm, which its wheels bundle (with HarfBuzz) but which `dlopen`s
**FriBiDi** at run time, by the names `libfribidi.dylib` and
`/usr/local/lib/libfribidi.dylib`. Without it every label renders in Pillow's
BASIC layout: non-Latin titles get correct glyphs in the wrong order — subtly
wrong rather than obviously broken. Verify with:

```bash
.venv/bin/python3 -c "from PIL import features; print(features.check('raqm'))"
```

Where it's found depends on the Python. A Homebrew Python finds
`/opt/homebrew/lib` by itself. The macOS system Python (3.9) doesn't, and neither
a `~/lib` symlink nor preloading the library with `ctypes` helps (both tried);
only `DYLD_FALLBACK_LIBRARY_PATH` does, and the loader reads it at process start,
so code can't set it. `install_server.sh` puts it in the launchd plist (launchd
passes it through, and the `dt_label` subprocess inherits it); interactive use
needs it in the shell profile (README).

So that it is never silent, `_font_for()` warns once per string on stderr when
`_needs_shaping()` (combining marks, or RTL letters)
and `_can_shape()` is False. `TestComplexScriptShaping` checks the shaping
itself by comparing against the same face forced to `Layout.BASIC`; it skips
where Raqm is missing, so a machine without FriBiDi doesn't fail the suite.

**Raqm changes Latin too.** Once Raqm is active, Pillow lays out *all* text
through it, so Latin gets the font's kerning and runs slightly narrower than
under BASIC. Layout is measured by the same engine that draws, so the QR can't
collide; at most a line that used to wrap may now fit.

---

## Notable Quirks

- **macOS-only features**: `install_server.sh` (launchd), Arial font paths. The rest works on Linux.
- **Font fallback is best-effort**: it can only pick from faces installed on the machine. A script with no installed font prints boxes plus a stderr warning rather than failing the job. Bold/condensed styles are not preserved when falling back — script fallback faces are regular weight only.
- **Beatport client ID**: scraped from a docs page JS bundle via regex. If Beatport updates their page structure this will break; run `python3 beatport.py --setup` to force a re-auth which will re-scrape it.
- **WAV regions**: Reaper writes track boundaries into the WAV `smpl` chunk as loop points. If region count doesn't match the Discogs tracklist, `dt_process` falls back to consecutive cue positions with a dynamic minimum-duration heuristic.
- **ID3 version**: writes ID3v2.3 (encoding=3, UTF-8), not v2.4.
- **Missing fields read as `""`, never `None`**: Discogs sends `null` for fields it has nothing for. `country` is null on ~1% of releases and used to print as "None" on labels, because a key holding `null` defeats `.get(key, "")`. Every `DiscogsRelease`/`DiscogsTrack` text accessor goes through `_text()`, so null or missing becomes `""`. `getYear()` also treats `0`, Discogs' placeholder for "unknown", as blank. As `"0"` it tagged files with year 0000 and made Beatport's year gate (`if year and bp_year`) reject every candidate. `compileListData()` skips blank entries rather than joining them as "None" or a dangling " / ". The label header joins only the year/country and label/catno parts that exist, so a blank one leaves no gap or misaligned text.
- **Lookalike letters in positions**: r38873646 lists its C side as `С1`, `С2` with a Cyrillic Es (U+0421). `get_side()` saw no side, so those tracks printed first under "Tracks", and a pre-split `38873646C1.flac` couldn't have found its track. `DiscogsRelease.__init__` now runs the tracklist through `_clean_tracklist()`, whose `_position()` folds fullwidth forms (NFKC) and maps Cyrillic and Greek letters drawn like Latin ones, so every reader (labels, `dt_process`, track scopes, the CD rule, Beatport) sees `C1`. Letters with no Latin twin are left alone. It was the only such release in the 1,284 cached. The test helpers (`make_release`, `_make_release`) call the same function rather than copying the filter.
- **Empty `labels`/`artists` lists**: Discogs returns `labels: []` for some releases (r3060397, a self-released CD). `compileListData()` returns `""` for an empty or missing list; it used to raise `IndexError` and crash `dt_label`. The label line then shows only what exists. The audio comment tag becomes `" [] Discogs: N"`, which is ugly but still matches `comment_regex`, so it is left alone because that format is load-bearing for re-reads.
- **Discogs consumer keys**: the OAuth consumer key/secret are hardcoded public demo credentials. They are not secret.
- **dt_server's worker thread starts in `main()`, not at import**: importing dt_server (as the test suite does) must not spawn a thread that races the caller for queued jobs or launches real dt_label subprocesses. Tests call `_execute_job` directly.
- **Flask sorts JSON keys**, so `/progress` returns `stages` alphabetically rather than in pipeline order. The popup renders in DOM order and ignores this; the canonical order is also returned as a `stages` array.
