# TODO

Pre-existing bugs found while working on other changes. **Each is fixed test-first:**
write a test that reproduces the bug and fails, commit to it, then make the fix
and show the same test passing. Prefer real cached data (`tests/conftest.py`
`make_release`) over invented fixtures.

## Bugs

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
- **TempoCNN as a second-opinion BPM detector.** Surveyed 2026-11-13: it would
  fill ~60% of today's blanks, every new value backed by ≥ 3 independent
  detectors. Cost: `essentia` → `essentia-tensorflow` (+~440 MB) and a 5 MB model.

## Environment

- [x] **ffmpeg wasn't installed on this machine**, though CLAUDE.md lists it as a
  `dt_process` dependency. Installed 2026-12-07 (ffmpeg 9.1, Homebrew).

- [ ] **Pillow has no Raqm, so complex scripts aren't shaped.** `features.check('raqm')`
  is False on both the 3.13 venv (Pillow 12.1) and system 3.9 (Pillow 11.3), and
  so are `fribidi` and `harfbuzz`. Devanagari and Arabic titles get the right
  glyphs in the wrong order (see CLAUDE.md, Font fallback). CJK is unaffected,
  since it needs no shaping. Probable fix: Pillow's wheels bundle a Raqm that loads
  FriBiDi at runtime, so `brew install fribidi`. Unverified: macOS's loader may not
  search `/opt/homebrew/lib`. Test first: a label test that renders a Devanagari
  matra and checks it is drawn before its consonant.
