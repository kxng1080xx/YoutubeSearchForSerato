# Serato YouTube

A compact always-on-top search bar for YouTube. Search, click a result to
download it as tagged audio into `~/Music/YouTube`, then drag it onto a
Serato or VirtualDJ deck. Downloads are added to a `YouTube` crate in
`~/Music/_Serato_/Subcrates`.

## Full app and compact bar

The app opens as a full window with **Search**, **Mix → Crate**, **Crates** and
**Settings**. **⤡ Compact bar** switches to the small always-on-top search bar
that sits over Serato or VirtualDJ; **⤢** on the bar switches back. In
Settings, pick your DJ software: Serato, VirtualDJ or both.

## Mix → Crate

Paste a DJ mix (YouTube, SoundCloud or Mixcloud link) and the app rebuilds it
as a crate:

1. It finds the tracks, in order: from the video's chapters, the tracklist in
   the description, or a tracklist in the comments. If there is none, it
   downloads the mix audio and identifies a clip every 30 seconds with Shazam.
2. For each track it looks in YouTube Music's Songs list first (the studio
   release, with its real length), then searches YouTube: "(Official Audio)"
   uploads and "Artist - Topic" channels first, never live versions, remixes,
   sped-up edits or uploads far off the song's length unless the tracklist
   says so. Songs it has downloaded before match instantly. Uncertain matches
   are marked ⚠; pick another upload from the list or double-click the
   track to fix its name (or paste a YouTube link).
3. **Download & build crate** saves them as `01 - Artist - Title`,
   `02 - …` with track numbers in the tags, into a crate named after the mix.
   In Serato, sort the crate by the track-number column for mix order;
   VirtualDJ gets an ordered playlist (Lists & Advice → Playlists). If an
   upload is removed, the next best one is used. For age-restricted songs,
   pick the browser you're signed in to YouTube with under Settings →
   YouTube sign-in.

Shazam recognition uses the unofficial `shazamio` library. Shazam rate-limits
heavy use: the app sends one clip at a time and waits a minute when asked to
slow down.

## What to play next (Next ▸)

When you drop a track onto a deck, the list switches to what to play next and the bar shows `next after: <track>`. **Next ▸** does the same on demand (for the highlighted result if you have not dragged one yet):

- Candidates come from YouTube's own Mix for that track, plus your
  downloaded tracks.
- Tracks Serato has analysed are checked against the one you played.
  Same tempo (±6%, or half/double time) or a compatible key on the
  Camelot wheel go to the top, marked like `✓ 100 BPM · 5A`.
- Ranking only uses BPM and key that Serato has already written into the
  files, so it gets better the more of your library Serato has analysed.

## Windows

Run `SeratoYouTube.exe`, or `Launch Serato YouTube.bat` from source.
`Ctrl+Shift+Y` shows and hides the bar from anywhere.

Download `SeratoYouTube-Windows.zip` from the latest [Actions run](../../actions)
(or a release), or build it yourself: `pyinstaller SeratoYouTube.spec`

## macOS

Download the disk image for your Mac from the latest
[Actions run](../../actions) (or a release): `SeratoYouTube-macOS-intel.dmg`
for Intel Macs, `SeratoYouTube-macOS-arm64.dmg` for Apple Silicon (M1 and
later). Open it and drag `SeratoYouTube.app` onto Applications.

The app is not signed, so the first launch needs one of:

- Right-click the app → **Open** → **Open**
- or in Terminal: `xattr -cr /Applications/SeratoYouTube.app`

Differences from Windows:

- No global hotkey. Use the menu-bar icon or the Dock icon instead.
- After a deck drop it refocuses Serato DJ Pro / Lite or VirtualDJ,
  whichever is running.
- "Open at Login" writes `~/Library/LaunchAgents/com.seratoyoutube.overlay.plist`.

The build runs on GitHub Actions (`.github/workflows/build-macos.yml`) on
every push to `main`, for both Intel and Apple Silicon.
