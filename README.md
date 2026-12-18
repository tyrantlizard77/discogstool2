# discogstool2

A Python toolkit for digitizing vinyl records and managing your music collection with automatic metadata tagging from Discogs.

## Overview

discogstool2 helps you process audio recordings from vinyl records and automatically tag them with accurate metadata from the Discogs database. It can split multi-track WAV files, normalize audio levels, convert between formats, and organize your collection.

## Features

- **Automatic Metadata Tagging**: Fetches release and track information from Discogs API
- **Multi-track WAV Splitting**: Automatically splits single WAV files into individual tracks using regions
- **Audio Processing**: Peak normalization, and conversion to ALAC or AIFF
- **Collection Management**: Compare your local files against your Discogs collection
- **Cover Art**: Automatically downloads and embeds album artwork
- **Format Support**: Handles WAV, FLAC, MP3, M4A, AAC, and AIFF files
- **Local Caching**: SQLite database caches Discogs API responses to minimize API calls
- **Browser Extension** (Firefox and Chrome): one-click label printing from any Discogs release page
- **Mac app**: a menu-bar app on a DMG with everything included (see [Installing the Mac app](#installing-the-mac-app))

## Installing the Mac app

On a Mac with Apple Silicon and macOS 15 or later, you don't need anything below this section: the app includes Python, ffmpeg, normalize and everything else.

1. Download `DiscogsTool-<version>.dmg` from the [latest release](https://github.com/tyrantlizard77/discogstool2/releases/latest), open it and drag **DiscogsTool** into **Applications**.
2. Open it. macOS says it "could not verify" DiscogsTool, because the app isn't notarised by Apple (that needs a paid developer account). Click **Done**.
3. Open **System Settings › Privacy & Security**, scroll to the message about DiscogsTool and click **Open Anyway**, then confirm. This is needed once.
   In Terminal, `xattr -dr com.apple.quarantine /Applications/DiscogsTool.app` does the same.
4. DiscogsTool runs in the menu bar, as a record with a label on it. Choose **Settings…** to connect Discogs and Beatport and set up your label printer.
5. **Get the Browser Extension…** in the same menu leads to the extension, and **Install Command-Line Tools…** puts `dt_label`, `dt_process`, `dt_collection` and `dt_bpm` on your PATH.

Settings and caches live in `~/.discogstool`, as they do for a source install, so moving between the two keeps them. If you used `install_server.sh` before, the app offers to remove that server, since both use the same port. The server's log is in `~/Library/Logs/DiscogsTool/server.log` (**Open Log**).

The rest of this README is about running from source.

## Prerequisites

### System Dependencies

On macOS, everything is in the [`Brewfile`](Brewfile):

```bash
brew bundle
```

| Tool | Used by | Ubuntu |
|------|---------|--------|
| **ffmpeg** | `dt_process`: FLAC decoding, AIFF/ALAC encoding | `apt install ffmpeg` |
| **fribidi** | `dt_label`: shaping Devanagari, Arabic and Hebrew titles (see below) | `apt install libfribidi0` |
| **node** | the extension tests; `sign_extension.sh` (npm, for `web-ext`) | `apt install nodejs npm` |
| **flac** (optional) | tests only: checks `dt_process`'s FLAC decoding against `flac -d` | `apt install flac` |
| **normalize** | `dt_process`: peak normalisation | `apt install normalize-audio` |

**Why fribidi.** Pillow lays out complex scripts (Devanagari's reordered vowel signs, Arabic's joined letters, right-to-left Hebrew) only through Raqm, which it ships but which loads FriBiDi at run time. Without it those titles print with the right letters in the wrong order, and `dt_label` warns on stderr. A Homebrew Python finds Homebrew's FriBiDi by itself. The macOS system Python (3.9) doesn't search `/opt/homebrew/lib`, so with it, export this in your shell profile (`install_server.sh` sets it for dt_server):

```bash
export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib:/usr/lib
```

Check with:

```bash
.venv/bin/python3 -c "from PIL import features; print(features.check('raqm'))"
```

### Python Dependencies

Python 3.9 or newer. The Python that ships with macOS (`/usr/bin/python3`, 3.9) works, so Homebrew Python is optional.

```bash
pip install -r requirements.txt
```

Required packages:
- mutagen (audio metadata handling)
- tqdm (progress bars)
- python3-discogs-client (Discogs API integration)
- numpy (audio data processing)
- urllib3 (HTTP requests)

### Discogs Account

You need a Discogs account. On first run, the tool will:
1. Display an authorization URL
2. Ask you to visit the URL and authorize the application
3. Prompt you to enter the verification code
4. Store your credentials in `~/.discogstool/discogs_auth`

## Installation

1. Clone this repository
2. Install system dependencies: `brew bundle` (see [System Dependencies](#system-dependencies))
3. Install Python dependencies: `pip install -r requirements.txt`
4. Make the scripts executable: `chmod +x dt_process dt_collection`

## Recording Workflow

**Important**: This tool does NOT record audio from your turntable. It's a post-processing tool that works with audio files you've already captured using [Reaper](https://www.reaper.fm/).

### Step 1: Record the Vinyl

1. Connect your turntable to your computer via audio interface/USB
2. Create a new Reaper project and set up your audio input
3. Record the entire side of the vinyl as a single take
4. Stop recording when the side finishes

### Step 2: Create Regions for Track Boundaries

**Important**: Use **Regions**, not just markers. Regions define both the start AND end of each track, allowing for precise boundaries even when there's silence between tracks.

1. Select the audio range for the first track by clicking and dragging
2. Press **Shift+R** (or right-click → Create Region from Selection)
3. Repeat for each track on the recording
4. Region names are optional - the tool only uses the boundaries

#### Why Regions Matter

If you only place markers at track starts (without defining regions), the tool will assume each track runs until the next marker. This causes problems when there's silence between tracks:

- **Without regions**: A 4-minute track followed by 1 minute of silence would be exported as 5 minutes
- **With regions**: The track is cut precisely at the region boundary you defined

### Step 3: Export the Audio

1. **File → Render** (or Ctrl+Alt+R)
2. Set Output Format to **WAV**
3. Name the file: `[r{RELEASE_ID}].wav`
   - Example: `[r12345678].wav`
   - Find the release ID from the Discogs URL: `https://www.discogs.com/release/12345678-...`
4. Under **"Embed metadata"** or **"Include"**, ensure these are enabled:
   - **"Write markers + regions"** - Critical for track splitting
5. Click **Render**

The regions are stored in the WAV file's `smpl` chunk as loop points, which dt_process reads to determine track boundaries.

### Step 4: Process with dt_process

Now use this tool to split, normalize, tag, and organize:

```bash
./dt_process -o ~/Music/Processed '[r12345678].wav'
```

The tool will:
- Split the WAV using your regions
- Fetch metadata from Discogs
- Normalize audio levels
- Convert to AIFF format
- Embed cover art
- Tag with all metadata (artist, title, year, label, etc.)
- Rename files appropriately

### Alternative: Individual Track Files

Instead of using regions, you can export each track separately:

1. Select the audio for each track individually
2. Export each as: `{RELEASE_ID}{POSITION}.wav`
   - Examples: `12345678A1.wav`, `12345678A2.wav`, `12345678B1.wav`
3. No regions needed with this method

## Usage

### Processing Audio Files (dt_process)

Convert and tag audio files with Discogs metadata.

#### File Naming Convention

Files must follow specific naming patterns to identify the Discogs release and track position:

**For individual tracks:**
```
{RELEASE_ID}{POSITION}.{EXTENSION}
```
Examples:
- `12345678A1.wav` - Release 12345678, track A1
- `12345678B.flac` - Release 12345678, track B
- `12345678A2.mp3` - Release 12345678, track A2

**For multi-track WAV files (to be split):**
```
[r{RELEASE_ID}].wav
```
Example:
- `[r12345678].wav` - Will be split into individual tracks based on cue markers

#### Basic Usage

```bash
./dt_process -o /path/to/output/directory file1.wav file2.flac [r12345].wav
```

#### Options

- `-o, --outdir` (required): Output directory for processed files
- `-v, --verbose`: Enable debug messages
- `-j, --jobs N`: Number of parallel normalization jobs (default: CPU count)

#### Examples

Process a single track:
```bash
./dt_process -o ~/Music/Processed 12345678A1.wav
```

Process multiple files:
```bash
./dt_process -o ~/Music/Processed 12345678A1.wav 12345678A2.wav 12345678B1.flac
```

Split and process a multi-track WAV file:
```bash
./dt_process -o ~/Music/Processed '[r12345678].wav'
```

#### What dt_process Does

1. **For WAV files with regions** (named `[rXXXX].wav`):
   - Reads regions from the `smpl` chunk (Reaper exports regions as loop points)
   - Falls back to consecutive cue marker positions if no regions found
   - Splits into individual tracks (minimum 30 seconds, or 6 seconds for releases with many short tracks)
   - Creates temporary files named `{RELEASE_ID}.{POSITION}.wav`

2. **For all audio files**:
   - Fetches metadata from Discogs (artist, album, track title, year, genre, label, etc.)
   - For WAV/FLAC: Peak-normalizes (see Normalization below), converts to 44.1kHz/16-bit ALAC or AIFF
   - For MP3: Copies and tags without re-encoding
   - Embeds cover artwork
   - Renames files to: `{ARTIST} - {TITLE} {TRACK_NUM} [{LABEL}].{ext}`

### Normalization

dt_process peak-normalizes each WAV/FLAC track with `normalize` (`normalize-audio` on Ubuntu) in `--peak` mode: the whole track is scaled by one constant so that its loudest sample reaches full scale. Nothing is compressed or limited. A track that would change by less than 1.5 dB is left alone.

From January to December 2026 dt_process used two-pass EBU R128 loudness normalization (ffmpeg's loudnorm, −14 LUFS) instead. It didn't work in practice and was reverted, along with the `--legacy-normalize` flag that selected peak mode.

### Managing Your Collection (dt_collection)

Analyze your music collection and compare it against your Discogs collection.

#### Basic Usage

```bash
./dt_collection /path/to/music/directory
```

#### Options

- `-c, --collection FILE`: CSV file exported from your Discogs collection
- `-u, --update-metadata`: Refresh metadata/images from Discogs for all found files
- `-n, --dry-run`: Show what would be done without making changes
- `-v, --verbose`: Output diagnostic messages
- `-Y, --min-year YEAR`: Ignore releases older than specified year

**Report options** (requires `-c`):
- `-a, --all-reports`: Generate all reports
- `-M, --missing`: Report tracks found locally but not in Discogs collection
- `-D, --discogs-missing`: Report releases in Discogs collection not found locally
- `-P, --partially-recorded`: Report releases that are only partially recorded

#### Examples

Scan a directory and update metadata:
```bash
./dt_collection -u ~/Music/Vinyl
```

Compare local files to Discogs collection:
```bash
./dt_collection -c ~/Downloads/collection.csv ~/Music/Vinyl
```

Generate all reports:
```bash
./dt_collection -c ~/Downloads/collection.csv -a ~/Music/Vinyl
```

Find what you haven't recorded yet:
```bash
./dt_collection -c ~/Downloads/collection.csv -D ~/Music/Vinyl
```

Dry run to see what would be updated:
```bash
./dt_collection -n -u ~/Music/Vinyl
```

#### Exporting Your Discogs Collection

1. Go to https://www.discogs.com/settings/exports
2. Request a new export
3. Download the CSV file when ready
4. Use this file with the `-c` option

## How It Works

### File Format and Metadata

Audio files are tagged with metadata stored in the comment field:
```
{LABEL} [{CATALOG_NUMBER}] Discogs: {RELEASE_ID}
```

This allows the tool to:
- Identify which Discogs release a file belongs to
- Refresh metadata when the release data changes
- Verify track counts match the release

### Data Storage

The tool creates a directory at `~/.discogstool/` containing:
- `discogs_auth`: OAuth tokens for Discogs API
- `discogs.db`: SQLite database caching API responses (7-day default cache)
- Cover art images (hashed by URI)

### Position Matching

The tool handles various track position formats:
- Standard: A1, A2, B1, B2
- Without numbers: A, B (treated as A1, B1)
- Double-sided: AA1, AA2 (for side B on some pressings)
- Alternative formats: 1B instead of B1
- With periods: A1., B2.

## Limitations

- **Regions**: Multi-track WAV splitting requires regions exported from Reaper (stored in the `smpl` chunk)
- **API Rate Limiting**: Discogs API has rate limits (the tool includes delays to handle this)
- **File Format**: Only processes files in supported formats (WAV, FLAC, MP3, M4A, AAC, AIFF)

## Troubleshooting

**"missing normalize utility"**
- Install normalize (macOS: `brew install normalize`, or `brew bundle`) or normalize-audio (Ubuntu)

**"Release XXXXX not found"**
- Verify the release ID exists on Discogs
- Check your internet connection
- The release may have been deleted or merged on Discogs

**"Unexpected region count"**
- The number of detected regions doesn't match the track count on Discogs
- Ensure you created regions (Shift+R), not just markers
- Check that the Discogs tracklist is accurate
- Run with `-v` to see which regions are being detected and their durations

**Tracks include unwanted silence at the end**
- You're using markers instead of regions - the tool is using the next marker as the track end
- In Reaper: use regions (Shift+R) to define precise start and end points for each track
- Make sure "Write markers + regions" is enabled when rendering

**"Couldn't find position X in release Y"**
- The track position in your filename doesn't exist in the Discogs release
- Check the tracklist on Discogs and verify your position labels

**Rate limiting errors**
- The tool includes automatic retry logic and delays
- If persistent, wait a few minutes and try again

## Firefox Extension

A browser extension lets you print a `dt_label` sleeve label directly from any Discogs release page — no terminal required.

### Setup

**1. Create and activate the virtual environment**

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**2. Start dt_server**

Run manually to monitor output:

```bash
.venv/bin/python3 dt_server
```

Or install as a login item so it starts automatically:

```bash
./install_server.sh
```

This generates a launchd plist with the correct paths for your machine,
installs it to `~/Library/LaunchAgents/`, and starts the server immediately.
Logs are written to `~/Library/Logs/discogstool/server.log`.

To stop and remove:

```bash
./install_server.sh --unload
```

**Settings page.** dt_server serves a page for connecting Discogs and Beatport and choosing the printer, so none of it needs the command line. Its address includes a secret that changes each time the server starts, and is saved privately (never to the log). Open it with:

```bash
open "$(cat ~/.discogstool/settings_url)"
```

To restart the server without reinstalling (e.g. after a code change):

```bash
launchctl kickstart -k gui/$(id -u)/com.discogstool.server
```

The `-k` flag kills any running instance first, so this doubles as a restart command.

**3. Load the extension in Firefox**

1. Navigate to `about:debugging`
2. Click **This Firefox** → **Load Temporary Add-on**
3. Select `firefox-ext/manifest.json`

**Temporary vs. permanent**: the `about:debugging` method is temporary — the extension disappears when Firefox restarts. For a permanent installation, sign it as **unlisted** on AMO using the provided script.

**4. Permanent Installation (signed .xpi)**

Requires npm (for `web-ext`). On the first run the script prompts for AMO API credentials and saves them to `~/.discogstool/amo_auth`; subsequent runs reuse them automatically.

1. Create free AMO API credentials at:
   `https://addons.mozilla.org/en-US/developers/addon/api/key/`

2. Run the signing script:
   ```bash
   ./sign_extension.sh
   ```
   The script signs the extension, saves the `.xpi` to `web-ext-artifacts/`, and opens it in Firefox.

3. Click **Add** when Firefox prompts.

4. Commit the stable copy so others can install without re-signing:
   ```bash
   git add discogs-label-printer.xpi
   git commit -m "Update signed extension"
   ```
   On another machine: drag `discogs-label-printer.xpi` into Firefox, or run:
   ```bash
   open -a Firefox.app discogs-label-printer.xpi
   ```

**Updating the extension after code changes**

1. Bump `"version"` in `firefox-ext/manifest.json`
2. Re-run `./sign_extension.sh`
3. Click **Add** in Firefox — the updated version replaces the old one

### Usage

1. Browse to any Discogs release page (e.g. `discogs.com/release/12345678-...`)
2. The label icon activates in the Firefox toolbar
3. Click it to open the print popup
4. Optionally toggle **Preview only**, and click **Print Label**

Preview mode renders the label as a PNG and opens it in a new tab. Print mode sends directly to the configured thermal printer.

The server port (default `5679`) is configurable in the popup footer and is saved between sessions.

### Regenerating icons

The extension's icons are drawn with the app's, by `packaging/make_icons.py`, which writes `ext/shared/icons/` along with the app, DMG and menu-bar icons:

```bash
.venv/bin/python3 packaging/make_icons.py
```

### Chrome Web Store

```bash
./prepare_chrome.sh          # dist/chrome-store/: zip, store images, listing.md
```

The first upload is made by hand in the dashboard (Google's API can't create an item), from what that writes. `docs/chrome-webstore-setup.md` has the steps; after them, `./publish_chrome.sh` releases new versions.

## Development

### Running Tests

The test suite uses [pytest](https://pytest.org). Install it alongside the project dependencies if you haven't already:

```bash
pip install pytest
pip install -r requirements.txt
```

Then run the full suite from the project root:

```bash
python3 -m pytest tests/
```

Run a single test file:

```bash
python3 -m pytest tests/test_wavfile.py
```

Run with verbose output to see individual test names:

```bash
python3 -m pytest tests/ -v
```

Stop on the first failure:

```bash
python3 -m pytest tests/ -x
```

The toolkit supports Python 3.9, the version macOS ships. If your venv uses a newer Python, check 3.9 too before relying on a change. `tests/test_py39_compat.py` catches the common 3.10+ constructs on any Python, but only a 3.9 run is proof:

```bash
/usr/bin/python3 -m venv /tmp/dt39 && /tmp/dt39/bin/pip install -r requirements.txt pytest
/tmp/dt39/bin/python -m pytest tests/
```

The suite covers all modules (`util`, `database`, `libtags`, `client_interface`, `wavfile`, `beatport`) and all top-level scripts (`dt_bpm`, `dt_collection`, `dt_label`, `dt_process`, `dt_server`). Scripts without a `.py` extension are loaded as modules using `importlib.machinery.SourceFileLoader`. Network calls and filesystem side-effects are isolated with `unittest.mock` so no Discogs credentials or local files are needed to run the tests.

### Building the Mac app

`packaging/build_app.sh` builds `DiscogsTool.app` and a DMG on an Apple Silicon Mac with the Xcode Command Line Tools; nothing else is needed. See CLAUDE.md ("Building the app") for how it works.

## License

See LICENSE file for details.