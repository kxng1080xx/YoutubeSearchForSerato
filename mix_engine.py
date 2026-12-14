"""
Mix → Crate: work out which tracks a DJ mix plays, in order, and find a clean
studio version of each on YouTube.

1. Tracklist written by people: the video's chapters, its description, or a
   pinned / top comment (lines like "12:34 Artist - Title").
2. No tracklist: download the mix audio, cut a short clip every few seconds and ask
   Shazam (via the unofficial `shazamio` library) what each clip is.
3. For each track, search YouTube and prefer "(Official Audio)" uploads and
   auto-generated "Artist - Topic" channels over videos, live versions, remixes
   and sped-up edits.
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import certifi
import yt_dlp

from serato_crate import ensure_directories
from yt_engine import FFMPEG_EXE, search_youtube

try:
    from ytmusicapi import YTMusic
except Exception:  # matching still works through plain YouTube search
    YTMusic = None

# aiohttp (used by shazamio) needs a CA bundle; the one macOS's Python points
# at may not exist inside a frozen .app.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())

# progress(message, fraction): fraction 0..1 for the current step, or None when unknown
Progress = Optional[Callable[..., None]]

MIN_TRACKS = 3          # fewer parsed lines than this is not a tracklist
# Shazam rate-limits bursts, so clips go one at a time with a gap between them.
SHAZAM_STEP = 30        # seconds of mix to the next clip when nothing was recognised
SHAZAM_SKIP = 60        # ... and after a song was recognised: no need to hear it again
SHAZAM_CLIP = 12        # seconds per clip
SHAZAM_GAP = 2.5        # seconds to wait between requests
SHAZAM_TIMEOUT = 20     # seconds before giving up on one request
SHAZAM_PAUSE = 60       # seconds to back off when Shazam says "rate limited"
SHAZAM_MAX_PAUSES = 5

# A link copied while a playlist or Mix plays carries "&list=…": read only that one video
# (a Mix never ends). The timeout makes a stalled connection fail instead of hanging.
_ONE_VIDEO = {"noplaylist": True, "socket_timeout": 30}

# ---------------------------------------------------------------- tracklists

_TS = r"(?<![\d:])(?:\d{1,2}:)?\d{1,2}:\d{2}(?![\d:])"
_SEP = re.compile(r"\s+[-–—~]\s+|\s*[–—]\s*")
_NUMBERING = re.compile(r"^\(?#?\d{1,3}\s*[\.\):\]]\s*|^#?\d{1,3}\s*[|]\s*|^#\d{1,3}\s+")
_UNKNOWN = {"id", "unknown", "?", "??", "???", "tba", "tbc", "unreleased", "id id"}
# Bracketed text worth keeping in a title; anything else in [] is usually a label.
_KEEP_BRACKETS = re.compile(r"remix|mix|edit|vip|dub|bootleg|flip|rework|version|refix|instrumental|acapella", re.I)


def _seconds(ts: str) -> int:
    parts = [int(p) for p in ts.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    h, m, s = parts
    return h * 3600 + m * 60 + s


def parse_track_line(line: str, start: Optional[int] = None) -> Optional[Dict]:
    """
    "12:34 Artist - Title [Label]" / "1. Artist – Title (03:10)" / "[1:02:03] A - B"
    -> {"start": seconds or None, "artist": ..., "title": ...}; None if not a track.
    `start` is given for chapter titles, which carry their own time.
    """
    s = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", line).strip().strip("•*►▶→▸·").strip()
    if not s or "http" in s.lower() or "www." in s.lower() or s.startswith(("@", "#")) and not re.match(r"#\d", s):
        return None

    edges = re.compile(r"^[\s|:\-–—.]+|[\s|:\-–—]+$")
    for m in re.finditer(r"[\[\(]?\s*(" + _TS + r")\s*[\]\)]?", s):
        # A timestamp counts at the start of the line (after an optional "01 |")
        # or at its end, not in the middle of a title.
        lead = s[: m.start()]
        if (len(lead) <= 6 and not re.search(r"[^\W\d_]", lead)) or m.end() >= len(s) - 1:
            start = _seconds(m.group(1))
            s = edges.sub("", s[: m.start()] + " | " + s[m.end():]).strip()
            break

    numbered = bool(_NUMBERING.match(s))
    s = edges.sub("", _NUMBERING.sub("", s, count=1)).strip()

    if start is None and not numbered:
        return None

    parts = _SEP.split(s, maxsplit=1)
    if len(parts) == 2:
        artist, title = parts[0].strip(), parts[1].strip()
    elif start is not None:
        artist, title = "", s
    else:
        return None

    # Drop a trailing [Label] / {Label}, keep [Remix] style info.
    title = re.sub(r"\s*[\[{]([^\]}]*)[\]}]\s*$",
                   lambda m: m.group(0) if _KEEP_BRACKETS.search(m.group(1)) else "", title).strip()
    title = re.sub(r"\s+\|.*$", "", title).strip()
    title = re.sub(r"\s*[\(\[]\s*official[^\)\]]*[\)\]]", "", title, flags=re.I).strip()

    if not title or len(title) > 150:
        return None
    if title.lower() in _UNKNOWN or (artist.lower() in _UNKNOWN and title.lower() in _UNKNOWN):
        return None
    if artist.lower() in _UNKNOWN:
        artist = ""
    return {"start": start, "artist": artist, "title": title}


def parse_tracklist(text: str) -> List[Dict]:
    tracks = [t for t in (parse_track_line(l) for l in (text or "").splitlines()) if t]
    return tracks if len(tracks) >= MIN_TRACKS else []


def _from_chapters(chapters: List[Dict]) -> List[Dict]:
    tracks = []
    for ch in chapters or []:
        t = parse_track_line(ch.get("title") or "", start=int(ch.get("start_time") or 0))
        if t and t["artist"]:
            tracks.append(t)
    return tracks if len(tracks) >= MIN_TRACKS else []


def _from_comments(url: str, progress: Progress) -> List[Dict]:
    if progress:
        progress("No tracklist in the chapters or description. Reading the top comments, "
                 "where DJs and fans often post one…")
    opts = {
        "quiet": True, "no_warnings": True, **_ONE_VIDEO, "skip_download": True,
        "ignore_no_formats_error": True, "getcomments": True,
        # top comments only, no replies: a tracklist is almost always pinned or near the top
        "extractor_args": {"youtube": {"max_comments": ["60", "60", "0", "0"], "comment_sort": ["top"]}},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
    except Exception:
        return []
    best: List[Dict] = []
    best_rank = (-1, -1)
    for c in info.get("comments") or []:
        tracks = parse_tracklist(c.get("text") or "")
        if not tracks:
            continue
        rank = (int(bool(c.get("is_pinned") or c.get("author_is_uploader"))), len(tracks))
        if rank > best_rank:
            best, best_rank = tracks, rank
    return best


_NOISE = re.compile(r"\s*[\(\[](?:album version|explicit|clean|remaster(?:ed)?(?: \d{4})?|\d{4} remaster(?:ed)?)[\)\]]", re.I)


def youtube_music_section(video_id: str) -> List[Dict]:
    """
    The "Music" list YouTube shows under a video: the songs its copyright system
    recognised in it, each with the official track's video id. Free and instant,
    but it only lists what YouTube detected, often a part of the mix.
    """
    import json
    import requests
    try:
        html = requests.get(f"https://www.youtube.com/watch?v={video_id}",
                            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US"},
                            cookies={"CONSENT": "YES+1"}, timeout=30).text
        m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
        data = json.loads(m.group(1)) if m else {}
    except Exception:
        return []

    songs: List[Dict] = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get("videoAttributeViewModel")
            if isinstance(v, dict):
                text = lambda x: (x.get("content") if isinstance(x, dict) else x) or ""
                vid = (((v.get("onTap") or {}).get("innertubeCommand") or {}).get("watchEndpoint") or {}).get("videoId", "")
                title, artist = _NOISE.sub("", text(v.get("title"))).strip(), text(v.get("subtitle")).strip()
                if title and not any(x["title"] == title and x["artist"] == artist for x in songs):
                    songs.append({"start": None, "artist": artist, "title": title, "video_id": vid})
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return songs


def fetch_mix_info(url: str) -> Dict:
    opts = {"quiet": True, "no_warnings": True, **_ONE_VIDEO, "skip_download": True, "ignore_no_formats_error": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    return {
        "id": info.get("id") or "",
        "title": info.get("title") or "Mix",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": int(info.get("duration") or 0),
        "description": info.get("description") or "",
        "chapters": info.get("chapters") or [],
        "url": info.get("webpage_url") or url,
    }


# ---------------------------------------------------------------- Shazam

def _download_mix_audio(url: str, folder: Path, progress: Progress, cancelled: Callable[[], bool]) -> Path:
    def hook(d):
        if cancelled():
            raise RuntimeError("Cancelled")
        if progress and d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = done / total * 100 if total else 0
            size = f"{done / 1e6:.0f} of {total / 1e6:.0f} MB" if total else f"{done / 1e6:.0f} MB"
            progress(f"No tracklist anywhere, so the app will listen to the mix. "
                     f"Downloading its audio first: {size} ({pct:.0f}%)…", pct / 100)

    opts = {
        # The same stream normal downloads use; YouTube refuses some low-bitrate ones (403).
        "format": "bestaudio/best",
        "outtmpl": str(folder / "mix.%(ext)s"),
        "quiet": True, "no_warnings": True, **_ONE_VIDEO, "noprogress": True,
        "concurrent_fragment_downloads": 8,
        "progress_hooks": [hook],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return Path(ydl.prepare_filename(info))


def _clip_wav(audio: Path, offset: int, length: int) -> bytes:
    if not FFMPEG_EXE:
        raise RuntimeError("ffmpeg not found")
    # A file, not a pipe: piped WAV has no length in its header and Shazam's decoder rejects it.
    clip = audio.parent / f"clip_{offset}.wav"
    subprocess.run(
        [FFMPEG_EXE, "-v", "error", "-y", "-ss", str(offset), "-t", str(length), "-i", str(audio),
         "-ac", "1", "-ar", "16000", str(clip)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        return clip.read_bytes()
    finally:
        clip.unlink(missing_ok=True)


def shazam_identify(
    url: str,
    duration: int,
    progress: Progress = None,
    cancelled: Callable[[], bool] = lambda: False,
    on_track: Optional[Callable[[Dict], None]] = None,
) -> tuple:
    """Download the mix audio and recognise the tracks in it: (tracks, note)."""
    tmp = Path(tempfile.mkdtemp(prefix="mixid_"))
    try:
        audio = _download_mix_audio(url, tmp, progress, cancelled)
        return recognize_audio(audio, duration, progress, cancelled, on_track)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def same_song(a: str, b: str) -> bool:
    """Titles of one song, ignoring "(Radio Edit)", "[Remastered]", "(feat. …)" and the like."""
    base = lambda t: _words(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t or "")) or _words(t)
    wa, wb = base(a), base(b)
    return bool(wa and wb) and min(_coverage(wa, wb), _coverage(wb, wa)) >= 0.8


def _is_blend(artist: str, title: str) -> bool:
    """Shazam sometimes matches another DJ's medley ("DJ X - Song A, Song B"): not a real song."""
    t = title.lower()
    if re.search(r"\b(medley|mashup|mash-up|megamix|mega mix|blend|mixtape|nonstop|non-stop)\b", t):
        return True
    return artist.lower().startswith("dj ") and bool(re.search(r",|\s/\s|\sx\s|\s\+\s", title))


def recognize_audio(
    audio: Path,
    duration: int,
    progress: Progress = None,
    cancelled: Callable[[], bool] = lambda: False,
    on_track: Optional[Callable[[Dict], None]] = None,
) -> tuple:
    """
    `on_track` is called with each new track the moment it is first heard, in mix order.
    Recognise the tracks in a mix file with Shazam: a clip every SHAZAM_STEP seconds,
    SHAZAM_SKIP after a song was recognised. Returns (tracks, note); note is set when
    Shazam stopped answering partway and the list is incomplete.
    """
    from shazamio import Shazam  # imported here: optional, and slow to import

    if not duration:
        duration = 3600
    first, last = min(15, max(0, duration - SHAZAM_CLIP)), max(1, duration - SHAZAM_CLIP)
    hits: Dict[int, Dict] = {}
    stopped_at: List[int] = []

    def shazam_client():
        # No hidden retries: a rate limit must come back to us at once, not hang.
        try:
            from aiohttp_retry import ExponentialRetry
            from shazamio.client import HTTPClient
            return Shazam(http_client=HTTPClient(retry_options=ExponentialRetry(attempts=1)))
        except Exception:
            return Shazam()

    async def run_all():
        shazam = shazam_client()
        pauses, clips, offset, gap = 0, 0, first, SHAZAM_GAP
        while offset < last and not cancelled():
            clips += 1
            hit = None
            try:
                wav = await asyncio.to_thread(_clip_wav, audio, offset, SHAZAM_CLIP)
            except Exception:
                wav = b""
            while wav and not cancelled():
                try:
                    r = await asyncio.wait_for(shazam.recognize(wav), SHAZAM_TIMEOUT)
                    t = (r or {}).get("track")
                    if t and _is_blend(t.get("subtitle") or "", t.get("title") or ""):
                        t = None  # another DJ's blend: listen again a bit later instead
                    if t:
                        key = t.get("key") or t.get("title")
                        new = not any(h["key"] == key or same_song(h["title"], t.get("title") or "")
                                      for h in hits.values())
                        hit = hits[offset] = {"key": key,
                                              "artist": t.get("subtitle") or "", "title": t.get("title") or ""}
                        if new and on_track:
                            on_track({"start": offset, "artist": hit["artist"], "title": hit["title"]})
                    break
                except Exception as e:
                    if "ratelimit" not in type(e).__name__.lower() and "rate limit" not in str(e).lower():
                        break  # a bad clip or a network blip: skip it
                    pauses += 1
                    gap = min(gap + 5, 20)  # Shazam's limit is tight: space the next clips out more
                    if pauses > SHAZAM_MAX_PAUSES:
                        stopped_at.append(offset)  # keep what we have instead of losing it all
                        return
                    for left in range(SHAZAM_PAUSE, 0, -1):
                        if cancelled():
                            return
                        if progress:
                            progress(f"Shazam asked us to slow down. Waiting {left}s, then carrying on "
                                     f"from {_clock(offset)} in the mix…", offset / duration)
                        await asyncio.sleep(1)
            if progress:
                found = len({h["key"] for h in hits.values()})
                progress(f"Listening with Shazam at {_clock(offset)} of {_clock(duration)} (clip {clips}). "
                         f"{found} track{'s' if found != 1 else ''} recognised so far…", offset / duration)
            # Heard a song: jump past most of it. Heard nothing (a blend, or unknown): look again soon.
            offset += SHAZAM_SKIP if hit else SHAZAM_STEP
            await asyncio.sleep(gap)

    asyncio.run(run_all())
    if cancelled():
        raise RuntimeError("Cancelled")
    note = (f"Shazam stopped answering at {_clock(stopped_at[0])}, so songs after that are missing. "
            f"Try again in an hour to find the rest.") if stopped_at else ""

    # Keep each track once, at the first time it was heard.
    tracks, seen = [], set()
    for offset in sorted(hits):
        h = hits[offset]
        if h["key"] in seen:
            continue
        seen.add(h["key"])
        tracks.append({"start": offset, "artist": h["artist"], "title": h["title"]})
    return tracks, note


def _clock(seconds: int) -> str:
    m, s = divmod(int(seconds or 0), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def identify_mix(
    url: str,
    force_shazam: bool = False,
    progress: Progress = None,
    cancelled: Callable[[], bool] = lambda: False,
    on_track: Optional[Callable[[Dict], None]] = None,
    on_info: Optional[Callable[[Dict], None]] = None,
) -> Dict:
    """
    Returns {"info": mix info, "source": where the tracks came from, "tracks": [...], "note"}.
    Tracks are in mix order: {"start", "artist", "title"} (+ "video_id" when YouTube named
    the official track). `on_track` gets each track as soon as it is known, in mix order, so
    matching and downloading can start while Shazam is still listening; `on_info` gets the
    mix's title and length as soon as they are read.
    """
    if progress:
        progress("Reading the mix: asking YouTube for its title, length, chapters and description. "
                 "This usually takes 5–10 seconds…")
    info = fetch_mix_info(url)
    if on_info:
        on_info(info)
    tracks, source = [], ""
    if progress:
        length = f", {_clock(info['duration'])} long" if info["duration"] else ""
        progress(f"Got “{info['title']}”{length}. Looking for a tracklist in its chapters and description…")
    note = ""
    if not force_shazam:
        tracks = _from_chapters(info["chapters"])
        source = "chapters"
        if not tracks:
            tracks, source = parse_tracklist(info["description"]), "description"
        if not tracks and not cancelled():
            tracks, source = _from_comments(info["url"], progress), "comments"
    listed: List[Dict] = []
    if not tracks and not cancelled() and info["id"]:
        if progress:
            progress("No written tracklist. Checking the songs YouTube itself recognised in this mix…")
        listed = youtube_music_section(info["id"])
        if len(listed) >= MIN_TRACKS and not force_shazam:
            tracks, source = listed, "youtube"
            note = (f"YouTube recognised {len(listed)} songs in this mix, listed in the order YouTube shows "
                    f"them. The mix may have more: tick “Listen with Shazam” to find the rest and their "
                    f"exact order.")
    if tracks:
        if any(t.get("start") is not None for t in tracks):
            tracks.sort(key=lambda t: t["start"] if t.get("start") is not None else 10 ** 9)
        for t in tracks:
            if source == "youtube":
                t["fixed"] = True  # already "Artist - Title"; only hand-written tracklists get flipped
            if on_track:
                on_track(t)
    elif not cancelled():
        emitted: List[Dict] = []

        def heard(t: Dict):
            emitted.append(t)
            t["fixed"] = True
            same = next((s for s in listed if same_song(s["title"], t["title"])), None)
            if same:
                t["video_id"] = same["video_id"]  # YouTube named the official track for this one
            if on_track:
                on_track(t)

        _, note = shazam_identify(info["url"], info["duration"], progress, cancelled, heard)
        tracks, source = emitted, "Shazam"
        # Songs YouTube listed that Shazam never heard go at the end (their place in the mix is unknown).
        for song in listed:
            if not any(t.get("video_id") == song["video_id"] for t in emitted):
                extra = dict(song, fixed=True)
                tracks.append(extra)
                if on_track:
                    on_track(extra)
    return {"info": info, "source": source, "tracks": tracks, "note": note}


# ---------------------------------------------------------------- matching

_STOP = {"the", "a", "an", "feat", "ft", "featuring", "x", "and", "with", "vs", "&", "official",
         "audio", "video", "music", "lyrics", "lyric", "hd", "hq", "topic", "vevo", "prod", "by"}
# Words that mean "not the plain studio version", unless the tracklist asks for them.
_VARIANTS = {
    "live": 4, "remix": 3, "sped": 5, "speed": 5, "slowed": 5, "reverb": 5, "nightcore": 6,
    "cover": 4, "karaoke": 6, "instrumental": 4, "8d": 6, "hour": 6, "loop": 4, "extended": 2,
    "acapella": 5, "cappella": 5, "boosted": 5, "mashup": 4, "dub": 2, "vip": 2, "edit": 1.5,
    "reaction": 6, "tutorial": 6, "lesson": 6, "dance": 2, "choreography": 6, "concert": 4,
    "performance": 3, "session": 2, "teaser": 5, "snippet": 5, "preview": 5, "recorded": 3,
}


def _words(text: str) -> List[str]:
    text = re.sub(r"[^\w\s]", " ", (text or "").lower().replace("&", " and "))
    return text.split()


def _coverage(needle: List[str], hay: List[str]) -> float:
    """Share of the needle's words found in hay. "Sha La La" also covers "Shalalala"."""
    words = [w for w in needle if w not in _STOP] or needle
    if not words:
        return 0.0
    cov = sum(w in hay for w in words) / len(words)
    if cov < 1 and len("".join(words)) >= 4 and "".join(words) in "".join(hay):
        return 1.0
    return cov


def _hay(cand: Dict) -> List[str]:
    return _words(cand.get("raw_title") or cand.get("title")) + _words(cand.get("uploader"))


def score_candidate(artist: str, title: str, cand: Dict) -> float:
    """How likely `cand` is the studio version. Tracklists can be "Song - Artist", so try both ways."""
    if not artist:
        return _score(artist, title, cand)
    return max(_score(artist, title, cand), _score(title, artist, cand))


def _sure(artist: str, title: str, cand: Dict) -> bool:
    hay = _hay(cand)
    return _coverage(_words(title), hay) >= 0.75 and (not artist or _coverage(_words(artist), hay) >= 0.5)


def _score(artist: str, title: str, cand: Dict) -> float:
    raw = cand.get("raw_title") or cand.get("title") or ""
    uploader = cand.get("uploader") or ""
    hay = _hay(cand)
    wanted = set(_words(artist) + _words(title))

    title_cov = _coverage(_words(title), hay)
    artist_cov = _coverage(_words(artist), hay) if artist else 0.5
    score = 6 * title_cov + 3 * artist_cov

    low = raw.lower()
    if re.search(r"official\s+audio", low):
        score += 3
    if uploader.lower().endswith("- topic"):
        score += 3          # YouTube Music's auto-generated studio track
    elif "audio" in low.split():
        score += 1
    if re.search(r"official\s+(music\s+)?video|vevo", low + " " + uploader.lower()):
        score += 1
    if artist and _coverage(_words(artist), _words(uploader)) >= 0.99:
        score += 2          # the artist's own channel
    if "lyric" in low:
        score -= 0.5

    for word, penalty in _VARIANTS.items():
        if word in hay and word not in wanted:
            score -= penalty

    duration = int(cand.get("duration") or 0)
    if duration and (duration < 60 or duration > 900):
        score -= 6
    return score


# ---- YouTube Music: studio songs with exact artist / title / length

_ytm_local = threading.local()


def _ytm():
    if YTMusic is None:
        return None
    if getattr(_ytm_local, "client", None) is None:
        _ytm_local.client = YTMusic()
    return _ytm_local.client


def music_search(artist: str, title: str, limit: int = 5) -> List[Dict]:
    """Songs from YouTube Music's "Songs" list (official studio releases), as search candidates."""
    try:
        client = _ytm()
        found = client.search(f"{artist} {title}".strip(), filter="songs", limit=limit) if client else []
    except Exception:
        return []
    out = []
    for song in found or []:
        vid = song.get("videoId") or ""
        if len(vid) != 11 or song.get("isAvailable") is False:
            continue
        names = [a.get("name") for a in song.get("artists") or [] if a.get("name")]
        out.append({
            "id": vid,
            "raw_title": f"{', '.join(names)} - {song.get('title') or ''}",
            "title": song.get("title") or "",
            "artist": ", ".join(names),
            "uploader": f"{names[0]} - Topic" if names else "",
            "album": (song.get("album") or {}).get("name") or "YouTube",
            "duration": int(song.get("duration_seconds") or 0),
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
            "url": f"https://www.youtube.com/watch?v={vid}",
            "downloaded": False,
            "file_path": "",
            "source": "music",
        })
    return out


def _music_fit(artist: str, title: str, cand: Dict) -> bool:
    """A YouTube Music song is this track: same song title, the artist among its artists, not a remix/live/etc."""
    wanted = set(_words(artist) + _words(title))
    if any(w in _VARIANTS and _VARIANTS[w] >= 2 and w not in wanted for w in _words(cand["title"])):
        return False
    for a, t in ((artist, title), (title, artist)) if artist else ((artist, title),):
        if same_song(t, cand["title"]) and (not a or _coverage(_words(a), _words(cand["artist"])) >= 0.5):
            return True
    return False


def _length_penalty(duration: int, expected: int) -> float:
    """Uploads much longer or shorter than the studio song: extended mixes, compilations, clips."""
    if not (duration and expected):
        return 0
    off = abs(duration - expected)
    if off <= 20 or off / expected <= 0.15:
        return 0
    return 2 if off / expected <= 0.35 else 5


# ---- remembered matches: songs that come back in later mixes match instantly

_CACHE_LOCK = threading.Lock()
_CACHE_FILE = ".match_cache.json"
_KEEP = ("id", "raw_title", "title", "artist", "uploader", "album", "duration", "thumbnail", "url", "source")


def _cache_key(artist: str, title: str) -> str:
    """Same key for "Artist - Song" and "Song - Artist"."""
    return " | ".join(sorted(" ".join(_words(x)) for x in (artist or "", title or "")))


def _cache_path(base_dir: Optional[Path]) -> Path:
    return ensure_directories(base_dir) / _CACHE_FILE


def _cache_load(base_dir: Optional[Path]) -> Dict:
    try:
        return json.loads(_cache_path(base_dir).read_text(encoding="utf-8"))
    except Exception:
        return {}


def cached_match(artist: str, title: str, base_dir: Optional[Path] = None) -> List[Dict]:
    with _CACHE_LOCK:
        cands = _cache_load(base_dir).get(_cache_key(artist, title)) or []
    return [dict(c, score=99 if i == 0 else 50, confidence="high", cached=True) for i, c in enumerate(cands)]


def remember_match(names: List[tuple], cands: List[Dict], base_dir: Optional[Path] = None):
    """Store the upload that worked (first) and its alternatives under each (artist, title)."""
    keep = [{k: c.get(k) for k in _KEEP} for c in cands[:5] if c.get("id")]
    if not keep:
        return
    with _CACHE_LOCK:
        data = _cache_load(base_dir)
        for artist, title in names:
            if title:
                data[_cache_key(artist, title)] = keep
        try:
            path = _cache_path(base_dir)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass


def match_track(artist: str, title: str, base_dir: Optional[Path] = None, limit: int = 6) -> List[Dict]:
    """
    Best YouTube uploads for a track, best first. Each candidate gets
    `score` and `confidence` ("high" / "low").

    1. a match remembered from an earlier download
    2. YouTube Music's Songs list: the studio release, with its real length
    3. plain YouTube search, scored, with uploads far off the studio length pushed down
    """
    cached = cached_match(artist, title, base_dir)
    if cached:
        return cached[:limit]

    name = f"{artist} - {title}" if artist else title
    cands = music_search(artist, title)
    for c in cands:
        c["fit"] = _music_fit(artist, title, c)
        c["score"] = score_candidate(artist, title, c) + (1 if c["fit"] else -4)
    sure = [c for c in cands if c["fit"]]
    expected = max(sure, key=lambda c: c["score"])["duration"] if sure else 0

    if len(sure) >= 2:
        queries = []                          # two studio uploads found: enough, skip the slow search
    elif sure:
        queries = [f"{name} official audio"]  # one more option in case that upload fails
    else:
        queries = [f"{name} official audio", name]
    seen = {c["id"] for c in cands}
    for query in queries:
        try:
            found = search_youtube(query, max_results=8, base_dir=base_dir)
        except Exception:
            found = []
        for c in found:
            if c.get("id") and c["id"] not in seen and len(c["id"]) == 11:
                seen.add(c["id"])
                c["score"] = score_candidate(artist, title, c) - _length_penalty(int(c.get("duration") or 0), expected)
                cands.append(c)
        best = max((c["score"] for c in cands), default=0)
        if best >= 9:       # title and artist both found, plus an "official audio" style bonus
            break
    cands.sort(key=lambda c: -c["score"])
    for c in cands:
        ok = c.pop("fit") if "fit" in c else _sure(artist, title, c) or (artist and _sure(title, artist, c))
        c["confidence"] = "high" if ok and c["score"] >= 7 else "low"
    return cands[:limit]


def crate_name_for(mix_title: str) -> str:
    """'Fred again.. | Boiler Room: London' -> 'Fred again - Boiler Room London'"""
    name = re.split(r"\s+(?:ft\.?|feat\.?|featuring)\s+", mix_title or "Mix", maxsplit=1, flags=re.I)[0]
    name = re.sub(r"\s*[|:]\s*", " - ", name)
    name = re.sub(r"[<>\"/\\?*%\x00-\x1f]", "", name)
    name = re.sub(r"(\s*-\s*)+", " - ", name).strip(" -.")
    return name[:70] or "Mix"


def swap_vote(track: Dict, cand: Optional[Dict]) -> int:
    """+1 if the YouTube match shows the tracklist wrote "Song - Artist", -1 if it wrote "Artist - Song", 0 if unclear."""
    artist, title = track.get("artist") or "", track.get("title") or ""
    if not (cand and artist):
        return 0
    yt_a, yt_t = _words(cand.get("artist")), _words(cand.get("title"))
    a, t = _words(artist), _words(title)
    a_as_artist, a_as_title = _coverage(a, yt_a), _coverage(a, yt_t)
    t_as_artist, t_as_title = _coverage(t, yt_a), _coverage(t, yt_t)
    if a_as_title > a_as_artist and t_as_artist > t_as_title:
        return 1
    if a_as_artist > a_as_title and t_as_title > t_as_artist:
        return -1
    if a_as_title > a_as_artist or t_as_artist > t_as_title:
        return 1 if (a_as_title + t_as_artist) > (a_as_artist + t_as_title) else 0
    return 0


def names_for(track: Dict, cand: Optional[Dict], swap_default: bool = False) -> tuple:
    """
    (artist, title) to tag a mix track with: the tracklist's names, swapped when
    the YouTube match shows the DJ wrote "Song - Artist". When this track alone
    can't tell, `swap_default` (what most of the mix's tracks showed) decides.
    """
    artist, title = track.get("artist") or "", track.get("title") or ""
    if not artist:
        if cand:
            return cand.get("artist") or "Unknown", cand.get("title") or title
        return "Unknown", title
    vote = swap_vote(track, cand)
    if vote > 0 or (vote == 0 and swap_default):
        return title, artist
    return artist, title


def mix_is_reversed(pairs: List[tuple]) -> bool:
    """pairs = [(track, best candidate)]: does most of this tracklist read "Song - Artist"?"""
    return sum(swap_vote(t, c) for t, c in pairs) > 0
