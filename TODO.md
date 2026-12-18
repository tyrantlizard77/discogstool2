# TODO

Pre-existing bugs found while working on other changes. **Each is fixed test-first:**
write a test that reproduces the bug and fails, commit to it, then make the fix
and show the same test passing. Prefer real cached data (`tests/conftest.py`
`make_release`) over invented fixtures.

## Bugs

- [x] **The Beatport password file was briefly world-readable.** `_save_auth`
  created `beatport_auth.json` with the default permissions, wrote the password,
  and only then set 0600. The Discogs token writer created new files 0600 but left
  an existing, looser file as it was. Both now make the file 0600 before writing.
  Found 2026-12-11. Tests were red first (`TestSaveAuthPermissions`,
  `test_token_file_already_readable_is_made_private`).
- [x] **`normalize` failures passed silently.** `normalize` 0.7.7 exits 0 even
  when it can't read a file ("this is not a PCM WAV file"), so `dt_process` encoded
  the track un-normalised and reported nothing. Found 2026-12-10. `normalize_peak`
  now fails on any error output. Tests were red first
  (`TestNormalizePeakReal.test_unreadable_file_raises`).
- [x] **Pre-split FLAC tracks above 16-bit or 48 kHz were never normalised.** Their
  intermediate WAV has a WAVE_FORMAT_EXTENSIBLE header (`flac -d` writes one for
  24-bit; ffmpeg for 24-bit or > 48 kHz), which `normalize` 0.7.7 can't read; see the
  item above. Reaper sides are unaffected: `wavfile.write` always writes plain PCM.
  Found 2026-12-10. `decode_flac` now writes the header itself. Tests were red
  first (`TestDecodeFlac.test_plain_pcm_header`,
  `test_decoded_flac_is_peak_normalised`).
- [x] **Every `dt_process` track took the peak-normalisation fallback.**
  `normalize_loudnorm` fell back to the external `normalize` tool whenever loudnorm's
  first pass reported `normalization_type: dynamic`, which the first pass always
  does (linear mode needs the `measured_*` values only pass 2 is given). So since
  7f7413c (2026-03-12) every track was peak-normalised, and failed outright where
  `normalize` wasn't installed (README called it optional). Found 2026-12-10, and
  moot the same day: loudnorm was reverted, and peak normalisation is now the only
  mode, with `normalize` a required dependency.
- [x] **`dt_find` voice input could never transcribe.** It called
  `recognize_apple()`, which SpeechRecognition doesn't have. Found 2026-12-10, and
  moot the same day: dt_find, voice input and all Anthropic use were removed as
  unused.
- [x] **Discogs catno placeholder "none" was treated as a real catalogue number.**
  r38114823 printed "[none]", and CatnoMatcher searched Beatport for "none".
  `getCatno()` now drops the placeholder. Tests were red first (`TestCatnoPlaceholder`
  in test_client_interface and test_beatport,
  `test_catno_placeholder_none_is_not_printed`).

- [x] **The "feat." stripper in `_normalize_title` deleted the mix name.**
  It now stops at a bracket. Tests were red first
  (`TestFeatStripperKeepsMixName`: r2595137 now matches by title alone).
  Across the collection, 6 releases gained correct matches (e.g. *State Of
  Mind*'s LA-4A and Noncompliant remixes), and no existing mapping changed.

- [x] **"(Original Version)" wasn't treated like "(Original Mix)".** Now stripped
  alike. Tests were red first (`TestOriginalVersion`, and r1500177 B1 → plain
  "Violencia"). Collection: *Violencia* B1 and *Wilmslow Road* A gained correct
  matches, and nothing else changed.

- [x] **`getLabelYear()` contradicted its own docstring.** The docstring promised
  `"2004 (2025)"` (original first); the code returns `"2025 (2004)"` (pressing
  first). Decided 2026-11-28: **the code is right.** It was already pinned by
  `TestGetLabelYear.test_repress_shows_pressing_then_original`, so only the
  docstring changed.

- [x] **Multi-artist names ignored Discogs' `join` field.** Labels now use
  `getArtistCredit()`: joins honoured, ANVs used, disambiguation removed per
  name. 99 headers and 152 compilation rows change, e.g. "DeepChord Presents
  Echospace". `getArtist()` keeps its " / " form on purpose: audio tags,
  filenames and Beatport searches use it, and changing it would make
  `dt_collection` flag every multi-artist file as stale. Tests were red first
  (`TestArtistCredit`, `TestArtistCreditOnLabel`).

- [x] **Non-split previews opened the continuation before the first label.**
  Continuations are now `label_cont1`, which sorts after `label` (as split
  mode's `disc2_cont1` does). Test was red first (`TestPreviewFileOrder`).

- [x] **`dt_bpm` printed beatport's DEBUG log to stderr even without `-v`.**
  beatport sets its own logger to DEBUG for `beatport.log`, and a propagated
  record skips the root's level, so `basicConfig`'s level-less stderr handler
  printed it (22 lines on r7212084). The stderr handler now carries the level.
  Tests were red first (`TestMainLogging`); the file still gets DEBUG.

## Matching gaps (blank today, not wrong)

Not bugs: since one-to-one matching (`4437e14`) these print no BPM rather than
another track's. Worth closing if they recur.

- r1277283 AA "Watamu Beach Rework" vs Beatport "Watamu Beach (Moritz Von
  Oswald Rework)": below threshold.
- r12560266 B2 "Boring Shit" (Remix: T1000 'Not So Boring') vs Beatport "(DJ
  T-1000 'Not So Boring' Remix)". Credits are only appended to *duplicated*
  titles, and "Boring Shit (Original)" is a different raw title.

## Decisions pending

- **152 BPM-cache rows from before the May 2026 Essentia-only policy** still
  print Beatport-only figures. Re-deciding them would blank 34 and shift 19 by
  ~1 BPM. Left alone on purpose; `--reverify` re-analyses a release on request.
- [x] **TempoCNN as a second-opinion BPM detector.** Added 2026-12-07 as step 3 of
  `_choose_bpm`, for blanks only. On 30 random house/techno releases it filled 25
  of 57 blanks, and another detector agreed on 24. **Worth revisiting** if wrong
  BPMs turn up:
  - The one probable miss sat exactly on the 0.84 threshold.
  - On ambient/IDM, half its fills had only Essentia's low-confidence reading
    behind them.

  Its fills are stored as `chosen_bpm`, but the readings are kept too, so a
  stricter rule could re-decide them (`WHERE cnn_bpm > 0`) without re-downloading.
- [x] **TempoCNN without TensorFlow.** essentia-tensorflow's TensorFlow was ~460 MB
  of a ~510 MB install, too much for the DMG app. The model is now converted to
  ONNX (`models/`) and run on onnxruntime with plain essentia. It gave the same
  readings as TensorFlow on 110 previews, including all 70 then cached.

## Test suite

- [x] **Nothing enforced "no network calls in the test suite".** While building
  TempoCNN, a reordering briefly made `test_no_essentia_raises` fetch a real
  Beatport URL, and the suite stayed green. `conftest.py`'s `_no_network` now
  blocks non-loopback lookups and connections, and fails the test at teardown
  even when the app swallowed the error. Tests were red first
  (`TestSuiteIsolation`). No existing test was leaking.

## Environment

- [x] **ffmpeg wasn't installed on this machine**, though CLAUDE.md lists it as a
  `dt_process` dependency. Installed 2026-12-07 (ffmpeg 9.1, Homebrew).

- [x] **Pillow had no Raqm, so complex scripts weren't shaped.** Pillow's wheels
  bundle Raqm but `dlopen` FriBiDi at run time. FriBiDi is now installed (2026-12-09,
  `Brewfile`); the Homebrew 3.13 venv finds it, and the system 3.9 needs
  `DYLD_FALLBACK_LIBRARY_PATH` (README; `install_server.sh` sets it for
  dt_server). `dt_label` now warns when text needs shaping it can't get.
  Tests were red first (`TestComplexScriptShaping`: the shaping test on 3.9
  without FriBiDi, the warning tests everywhere). r37718007 A2 now reads
  "दुनिया", not "दुनयिा". Side effect: Raqm kerns Latin too; across 1275 cached
  releases 3 continuous labels get 38–50 px shorter and nothing else changes.
- [ ] `tests/test_dt_label.py::TestRenderLabel::test_continuous_height_includes_qr_area` asserts arithmetic on constants (and leaves `profile` unused), so it can't fail. Replace it with a check on a rendered label, or delete it; `TestQrPlacement`-style pixel checks already cover the QR clearance.
