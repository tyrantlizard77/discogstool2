# TODO

Pre-existing bugs found while working on other changes. **Each is fixed test-first:**
write a test that reproduces the bug and fails, commit to it, then make the fix
and show the same test passing. Prefer real cached data (`tests/conftest.py`
`make_release`) over invented fixtures.

## Bugs

- [ ] **Discogs catno placeholder "none" is treated as a real catalogue number.**
  - *Evidence:* r38114823 prints "False Aralia **[none]**". `CatnoMatcher` searched
    Beatport for `catno='none'` (`beatport.log`). 2 of 1,260 cached releases.
  - *Cause:* `getCatno()` returns Discogs' "none" verbatim. `CatnoMatcher`'s
    `if not catno` guard doesn't catch it.
  - *Test first:* a release with `catno: "none"` → `getCatno() == ""`, so the
    label shows no `[none]` and CatnoMatcher skips rather than searching.

- [ ] **The "feat." stripper in `_normalize_title` deletes the mix name.**
  - *Evidence:* r2595137. All four Beatport versions, e.g. "Most Of This Moment
    feat. Holly Backler (Isolée Dub Mix)", normalise to "most of this moment".
    Duration currently rescues this release; titles alone can't.
  - *Cause:* `\bfeat\.?\s+\S+.*$` runs to the end of the string, through "(… Mix)".
  - *Test first:* `_normalize_title("X feat. Y (Dub Mix)")` keeps "dub mix", and
    r2595137 matches by title alone with durations removed.

- [ ] **"(Original Version)" isn't treated like "(Original Mix)".**
  - *Evidence:* r1500177 B1 "Violencia (Original Version)" normalises to
    "violencia version" and scores 0.69 against Beatport's plain "Violencia"
    (Beatport's own original). So it gets no BPM.
  - *Cause:* only "original mix" and a bare "original" are stripped; "version" is left.
  - *Test first:* r1500177 B1 matches Beatport "Violencia".

- [x] **`getLabelYear()` contradicted its own docstring.** The docstring promised
  `"2004 (2025)"` (original first); the code returns `"2025 (2004)"` (pressing
  first). Decided 2026-11-28: **the code is right.** It was already pinned by
  `TestGetLabelYear.test_repress_shows_pressing_then_original`, so only the
  docstring changed.

- [ ] **Multi-artist names ignore Discogs' `join` field.**
  - *Evidence:* r14739648 has artists joined "Lucy **&** Klock", but the label
    prints "Lucy / Klock".
  - *Cause:* `compileListData()` always joins with " / ".
  - *Test first:* `getArtist()` on that data uses the release's own joins.

- [ ] **Non-split previews open the continuation before the first label.**
  - *Evidence:* `dt_server` lists preview PNGs sorted by filename, and
    `{rid}_cont1.png` < `{rid}_label.png`. (Split mode was fixed: `disc2_cont1`
    sorts after `disc2`.)
  - *Test first:* a two-label preview's URLs come back as `label`, then `cont1`.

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

- **ffmpeg isn't installed on this machine**, though CLAUDE.md lists it as a
  `dt_process` dependency (`brew install ffmpeg`).
