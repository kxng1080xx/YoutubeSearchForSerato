# SeratoYouTube — project log and status

Compact always-on-top PyQt6 overlay: search YouTube, click to download tagged
audio into `~/Music/YouTube`, drag the row onto a Serato / VirtualDJ deck.
Downloads are written into a Serato `YouTube` crate in `~/Music/_Serato_/Subcrates`.

Last updated: 2026-12-14

## Layout

| File | What it does |
|---|---|
| `app.py` | Compact bar (Overlay), tray, mode switching, Windows single-instance glue, `main()` |
| `main_window.py` | Full window: Search, Mix → Crate, Crates, Settings pages and their workers |
| `ui_common.py` | Shared helpers, workers, result rows, `SearchMixin` (search/download/drag logic) |
| `mix_engine.py` | Mix → Crate: tracklist parsing, Shazam recognition, YouTube matching/scoring |
| `yt_engine.py` | yt-dlp search / download, "what to play next" suggestions |
| `serato_crate.py` | Music/Serato folders, `.crate` writer, audio tagging (mutagen) |
| `SeratoYouTube.spec` | PyInstaller spec for the Windows one-file exe |
| `.github/workflows/build-macos.yml` | macOS builds on GitHub Actions |
| `.github/workflows/build-windows.yml` | Windows exe on GitHub Actions (uses `SeratoYouTube.spec`) |

- Repo: https://github.com/kxng1080xx/YoutubeSearchForSerato (public, `main`)
- Songs (`YouTube/`, `Subcrates/`), `.venv`, `build/`, `dist/`, `*.exe` are gitignored.

## Run and build

- From source: `.venv\Scripts\python.exe app.py` (or `Launch Serato YouTube.bat`)
- Windows exe: `.venv\Scripts\pyinstaller.exe --noconfirm SeratoYouTube.spec`,
  then copy `dist\SeratoYouTube.exe` to the project root. On launch the app
  refreshes a copy on the Desktop (`_sync_desktop_copy`).
- GitHub Actions, on every push to `main`: `SeratoYouTube-macOS-intel.dmg`,
  `SeratoYouTube-macOS-arm64.dmg` and `SeratoYouTube-Windows.zip` (artifacts). Tag `v*`
  also attaches all three to a release. `SeratoYouTube.spec` has CRLF line endings: keep them.
- `.venv` uses Python 3.14 (`C:\Python314`). It was recreated after the move;
  rebuild it with `python -m venv .venv` + `pip install -r requirements.txt` if broken.

## Done (2026-10-31)

1. **macOS port.** Windows-only code is guarded by `IS_WIN` / `IS_MAC` in `app.py`:
   - global hotkey Ctrl+Shift+Y: Windows only (macOS would need Accessibility
     permission); menu-bar icon / Dock icon instead
   - single-instance mutex + process cleanup: Windows only (LaunchServices
     keeps a `.app` single-instance)
   - Run at Startup: registry on Windows, LaunchAgent
     `~/Library/LaunchAgents/com.seratoyoutube.overlay.plist` on macOS
   - refocus DJ app after a deck drop: `WindowFromPoint` on Windows,
     `open -a "Serato DJ Pro" | "Serato DJ Lite" | VirtualDJ` on macOS
   - open folder: `explorer` / `open`
   - fixed `to_serato_portable_path`: macOS paths became `//Users/...`; now `Users/...`
2. **macOS builds** on GitHub Actions for Intel (`macos-15-intel`, the main
   target) and Apple Silicon. Both pass; arch verified with `file`; ffmpeg
   (imageio-ffmpeg) is bundled. Minimum macOS is **13 Ventura**, set by PyQt6 6.11.
3. **"What to play next" (Next ▸ button).** Runs automatically right after a deck drop (status shows `next after: <title>`); the always-visible button reruns it, seeding from the last dragged track, else the highlighted result.
   - Candidates: YouTube's Mix for that video (`watch?v=ID&list=RDID`) plus local tracks.
   - Ranking: BPM and key that Serato has written into the files
     (`tmpo`, `----:com.apple.iTunes:initialkey`; ID3 `TBPM`/`TKEY`),
     compatible = BPM ±6% or half/double, or Camelot neighbour / relative key.
     Rows show `✓ 100 BPM · 5A`.
   - Mix fetch is capped (`playlistend` + `lazy_playlist`): 23s → ~2.6s.
4. Rebuilt the Windows exe with all of the above.
5. Moved the project from `C:\Users\Leon\.gemini\antigravity\scratch\serato-youtube`
   to `D:\Vs Code Projects\SeratoYoutube`.

## Done (2026-12-13)

1. **Full app + compact mode.** `ui_mode` setting (full / compact); ⤢ / ⤡ switch.
   `dj_target` setting (serato / vdj / both) picks the refocus app and whether mix crates get a VirtualDJ playlist.
2. **Mix → Crate** (`mix_engine.py`, `MixPage`). Tracklist from chapters → description →
   top 60 comments (pinned / uploader first) → Shazam. Matching scores "(Official Audio)",
   "- Topic", the artist's own channel; penalises live/remix/sped up/etc. Tries both
   "Artist - Song" and "Song - Artist" and flips a whole mix that is written reversed.
   Files `NN - Artist - Title`, `trkn`/`TRCK` tags; `ordered_tracks()` keeps numbered
   crates in name order (others newest first). Download falls back to the next match
   (age-restricted uploads fail).
3. **Python 3.12** via uv (`~/.local/bin/uv`, Python in `~/.local/share/uv`). The system
   Python 3.9 can only run yt-dlp 2025.10.14, whose downloads YouTube now rejects.
   `.venv` is 3.12: `uv venv --python 3.12 .venv && uv pip install -r requirements.txt pillow`.
4. Mac build: `pyinstaller --specpath build ... --collect-all shazamio --collect-all shazamio_core app.py`
   (see the workflow), DMG via `hdiutil create -srcfolder` with an Applications link.

Tested: tracklist mix (24 tracks) → matched, 4 downloaded into an ordered crate, Serato
crate order + tags + VirtualDJ m3u checked. Shazam recognised a single clip correctly.

## Done (2026-12-14): faster, steadier matching

1. **YouTube Music search** (`ytmusicapi`, `mix_engine.music_search`): the "Songs" list gives the
   studio release with exact artist / title / length. `_music_fit` = same song title (`same_song`),
   artist among its artists, no remix/live/etc. unless asked. Two fitting songs → no yt-dlp search
   (~1 s a track instead of ~5 s); one → one extra search for a fallback upload; none → old search.
2. **Length check**: plain YouTube uploads far off the studio length lose points (`_length_penalty`).
3. **Remembered matches**: `<music folder>/.match_cache.json`; written after each successful mix
   download (the upload that worked first), keyed so "Artist - Song" = "Song - Artist".
4. Matching already ran four tracks at a time (`MatchWorker`).
5. **YouTube sign-in** (Settings, `cookies_browser`): `download_youtube_track` retries an
   age-restricted video with `cookiesfrombrowser`. Untested with a real signed-in browser.
   Workflows install the newest yt-dlp on top of the pinned one and rebuild every Monday.
   Serato crate order: Serato DJ Pro 4 rebuilds dragged crates in its own order; sort by the
   track-number column (numbers come from our `trkn`/`TRCK` tags).
- Careful: tests that call `download_youtube_track` write real crates into `~/Music/_Serato_/Subcrates`.

## Not yet verified / next steps

- [ ] Full Shazam run on a tracklist-less mix: the first test (3 parallel requests + hidden
      retries) got this IP rate-limited by Shazam. Now sequential with a 1.5s gap and a
      60s back-off; re-test once the limit has lifted.
- [ ] Qt here can't list its plugins dir from the terminal sandbox: for scripted UI tests,
      copy `.venv/.../PyQt6/Qt6/plugins/platforms` elsewhere and set `QT_QPA_PLATFORM_PLUGIN_PATH`.

- [ ] Run the macOS build on a real Intel Mac (first launch: right-click → Open,
      or `xattr -cr`). Check drag-to-deck into Serato and that the crate shows up.
- [ ] If the target Mac is older than Ventura (macOS 12/11), build the Intel
      job with an older PyQt6 (Qt 6.7 or earlier).
- [ ] Suggestion ranking only covers files Serato has analysed (3 of 86 at
      the time). Running "Analyze Files" in Serato on the YouTube folder fixes that.
      Undownloaded YouTube candidates are unranked; ranking them needs audio analysis.
- [ ] Optional: global hotkey on macOS (needs Accessibility permission).
- [ ] Optional: sign / notarize for macOS (needs an Apple Developer account).
