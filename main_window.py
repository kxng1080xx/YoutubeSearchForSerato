"""
Full window: Search, Mix → Crate, Crates and Settings in one place.
The compact always-on-top bar (app.Overlay) is the other mode; both share settings.
"""

import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QProgressBar,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
)

import mix_engine as me
import yt_engine
from serato_crate import (
    ordered_tracks,
    read_local_youtube_tracks,
    sanitize_crate_name,
    write_m3u,
    write_virtualdj_playlist,
)
from ui_common import *  # noqa: F401,F403

FULL_STYLE = """
QWidget#full { background: #111216; }
QWidget { color: #E5E7EB; font-size: 13px; }
QLabel#h1 { font-size: 20px; font-weight: 700; color: #F9FAFB; }
QLabel#muted { color: #8B90A0; font-size: 12px; }
QLabel#status { color: #A5B4C3; font-size: 12px; }
QListWidget#nav { background: #0C0D10; border: none; border-right: 1px solid #23262E; outline: 0; padding-top: 10px; }
QListWidget#nav::item { padding: 10px 16px; color: #A1A6B4; border-left: 3px solid transparent; }
QListWidget#nav::item:selected { color: #FFFFFF; background: #1A1C22; border-left: 3px solid #FF0033; }
QLineEdit { background: #1B1E26; border: 1px solid #2E3340; border-radius: 6px; padding: 7px 10px;
            color: #F9FAFB; selection-background-color: #FF0033; }
QLineEdit:focus { border: 1px solid #FF0033; }
QComboBox { background: #1B1E26; color: #F3F4F6; border: 1px solid #2E3340; border-radius: 6px; padding: 5px 8px; }
QComboBox QAbstractItemView { background: #181A20; color: #F3F4F6; selection-background-color: #FF0033; }
QPushButton { background: #252934; color: #E5E7EB; border: 1px solid #363B48; border-radius: 6px;
              padding: 7px 14px; font-weight: 600; }
QPushButton:hover { background: #303543; border-color: #FF0033; }
QPushButton:disabled { color: #5B6070; border-color: #2A2D36; }
QPushButton#primary { background: #FF0033; border-color: #FF0033; color: white; }
QPushButton#primary:hover { background: #E0002D; }
QPushButton#primary:disabled { background: #4A1520; border-color: #4A1520; color: #9A8A8E; }
QListWidget { background: #15171C; border: 1px solid #23262E; border-radius: 8px; outline: 0; }
QListWidget::item { border-radius: 6px; margin: 1px 4px; }
QListWidget::item:hover { background: #1E2129; }
QListWidget::item:selected { background: #252935; }
QTableWidget { background: #15171C; border: 1px solid #23262E; border-radius: 8px; gridline-color: #1F2229;
               selection-background-color: #252935; }
QHeaderView::section { background: #1A1C22; color: #8B90A0; border: none; border-bottom: 1px solid #23262E;
                       padding: 6px; font-size: 11px; font-weight: 700; }
QCheckBox { color: #D1D5DB; spacing: 6px; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 2px; }
QScrollBar::handle:vertical { background: #353946; border-radius: 4px; min-height: 24px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
"""

FULL_ROW_W = 640


def _label(text: str, name: str = "") -> QLabel:
    lbl = QLabel(text)
    if name:
        lbl.setObjectName(name)
    if name in ("muted", "status"):
        lbl.setWordWrap(True)
    return lbl


def _button(text: str, slot, name: str = "") -> QPushButton:
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.clicked.connect(slot)
    return b


# ---------------------------------------------------------------- Search page

class SearchPage(SearchMixin, QWidget):
    """The compact bar's search, roomier. Settings come from the overlay."""

    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        self._search_token = 0
        self._search_workers: List[SearchWorker] = []
        self._downloads: Dict[str, DownloadWorker] = {}
        self._rows: Dict[str, ResultRow] = {}

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)
        lay.addWidget(_label("Search", "h1"))

        bar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search YouTube or paste a link…  (Enter)")
        self.search.returnPressed.connect(self.start_search)
        bar.addWidget(self.search, 1)
        self.next_btn = _button("Next ▸", self.start_suggest)
        self.next_btn.setToolTip("What to play next after the track you last dragged to a deck")
        bar.addWidget(self.next_btn)
        lay.addLayout(bar)

        self.status = _label("Click a result to download it into the active crate, then drag it onto a deck.", "status")
        lay.addWidget(self.status)

        self.results = ResultsList()
        self.results.row_pressed.connect(self.on_item_clicked)
        self.results.track_drag_completed.connect(self.on_track_drag_completed)
        lay.addWidget(self.results, 1)

    # settings live on the overlay
    def base_dir(self): return self.ov.base_dir()
    def active_crate(self): return self.ov.active_crate()
    def audio_format(self): return self.ov.audio_format()
    def clear_search_on_drop(self): return self.ov.clear_search_on_drop()
    def focus_dj_on_drop(self): return self.ov.focus_dj_on_drop()
    def dj_target(self): return self.ov.dj_target()

    def row_width(self) -> int:
        return max(FULL_ROW_W, self.results.viewport().width() - 12)

    def _set_results_height(self):
        pass  # the list fills the page


# ---------------------------------------------------------------- Mix → Crate

class IdentifyWorker(QThread):
    status = pyqtSignal(str, float)  # message, fraction 0..1 or -1 when unknown
    info = pyqtSignal(dict)          # the mix's title and length, as soon as they are read
    track_found = pyqtSignal(dict)   # each track the moment it is known, in mix order
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, url: str, force_shazam: bool):
        super().__init__()
        self.url, self.force_shazam, self._cancel = url, force_shazam, False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            self.done.emit(me.identify_mix(
                self.url, self.force_shazam,
                lambda msg, frac=None: self.status.emit(msg, -1.0 if frac is None else frac),
                lambda: self._cancel,
                on_track=lambda t: self.track_found.emit(dict(t)),
                on_info=lambda i: self.info.emit({k: i[k] for k in ("title", "duration")})))
        except Exception as e:
            self.failed.emit(str(e))


class MatchWorker(QThread):
    """Finds YouTube uploads for (row, artist, title) jobs, four at a time."""

    matched = pyqtSignal(int, list)

    def __init__(self, jobs: List[tuple], base_dir: Path):
        super().__init__()
        self.jobs, self.base_dir, self._cancel = jobs, base_dir, False

    def cancel(self):
        self._cancel = True

    def _exact(self, url: str) -> List[Dict]:
        return [dict(c, score=99, confidence="high") for c in search_youtube(url, base_dir=self.base_dir)[:1]]

    def _one(self, artist: str, title: str, video_id: str = "") -> List[Dict]:
        text = f"{artist} - {title}" if artist else title
        if text.startswith("http"):  # a pasted YouTube link: use exactly that video
            return self._exact(text)
        cands = me.match_track(artist, title, self.base_dir)
        if video_id:  # YouTube named the official track itself: put it first
            known = self._exact(f"https://www.youtube.com/watch?v={video_id}")
            cands = known + [c for c in cands if c.get("id") != video_id]
        return cands

    def run(self):
        with ThreadPoolExecutor(4) as pool:
            futures = {pool.submit(self._one, *job[1:]): job[0] for job in self.jobs}
            for f in as_completed(futures):
                if self._cancel:
                    break
                try:
                    cands = f.result()
                except Exception:
                    cands = []
                self.matched.emit(futures[f], cands)


class MixDownloader(QObject):
    """
    Downloads mix tracks into one crate as they are matched, several at a time (Settings), each saved as
    "NN - Artist - Title" so the crate keeps mix order. Falls back to the next upload when
    YouTube refuses one (age-restricted, removed, blocked here).
    """

    row_status = pyqtSignal(int, str, str)  # row, text, state: loading / ok / error
    row_done = pyqtSignal(int, str)         # row, file path ("" = failed or stopped)

    def __init__(self, crate: str, audio_format: str, base_dir: Path, workers: int = 3):
        super().__init__()
        self.crate, self.audio_format, self.base_dir = crate, audio_format, base_dir
        self.pool = ThreadPoolExecutor(max(1, min(8, workers)))
        self._cancel = False

    def cancel(self):
        self._cancel = True
        self.pool.shutdown(wait=False, cancel_futures=True)

    def submit(self, row: int, number: int, artist: str, title: str, cands: List[Dict], replace: str = "",
               lookup: tuple = ()):
        """`lookup` = the tracklist's (artist, title): the working upload is remembered under it too."""
        self.row_status.emit(row, "queued", "")
        self.pool.submit(self._run, row, number, artist, title, cands, replace, lookup)

    def _run(self, row, number, artist, title, cands, replace, lookup=()):
        if self._cancel:
            self.row_done.emit(row, "")
            return
        if replace:
            Path(replace).unlink(missing_ok=True)  # a different upload was picked for this track
        error = ""
        # A 403 usually means YouTube is refusing because many downloads run at once:
        # wait a moment and try the same upload again before falling back to another one.
        tries = [(i, c, retry) for i, c in enumerate(cands[:3]) for retry in (False, True)]
        for attempt, cand, retry in tries:
            if self._cancel:
                break
            if retry and "403" not in error:
                continue
            if retry:
                time.sleep(4 + random.random() * 4)
            note = "" if attempt == 0 else f" (upload {attempt + 1})"
            try:
                self.row_status.emit(row, ("retrying " if retry else "") + "0%" + note, "loading")
                path = download_youtube_track(
                    dict(cand, artist=artist, title=title),
                    progress_callback=lambda pct, _m: self.row_status.emit(row, f"{pct:.0f}%{note}", "loading"),
                    target_crate=self.crate,
                    audio_format=self.audio_format,
                    base_dir=self.base_dir,
                    file_stem=f"{number:02d} - {artist} - {title}",
                    track_number=number,
                )
                self.row_status.emit(row, "✓ in crate" + (" (another upload)" if attempt else ""), "ok")
                rest = [c for i, c in enumerate(cands) if i != attempt and c.get("confidence") == "high"]
                me.remember_match([(artist, title)] + ([lookup] if lookup else []), [cand] + rest, self.base_dir)
                self.row_done.emit(row, str(path))
                return
            except Exception as e:
                error = str(e)
        if self._cancel:
            self.row_status.emit(row, "stopped", "error")
        else:
            low = error.lower()
            reason = ("age-restricted (pick a browser under Settings → YouTube sign-in)" if "age" in low
                      else "unavailable" if "unavailable" in low else error[:50])
            self.row_status.emit(row, f"failed: {reason}", "error")
        self.row_done.emit(row, "")


COL_ON, COL_TIME, COL_TRACK, COL_MATCH, COL_STATUS = range(5)
STATE_COLORS = {"loading": "#FBBF24", "ok": "#34D399", "error": "#F87171", "warn": "#FBBF24", "": "#8B90A0"}
SOURCES = {"chapters": "the video's chapters", "description": "the tracklist in the description",
           "comments": "a tracklist in the comments", "Shazam": "listening with Shazam",
           "youtube": "the songs YouTube recognised in it"}


class MixPage(QWidget):
    """
    Paste a mix → each track is listed the moment it is identified, matched on YouTube,
    and (with "Download as found" on) downloaded into the crate straight away, so the
    crate fills up while Shazam is still listening.
    """

    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        self._identify: Optional[IdentifyWorker] = None
        self._matchers: List[MatchWorker] = []
        self._downloader: Optional[MixDownloader] = None
        self._reset_state()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)
        lay.addWidget(_label("Mix → Crate", "h1"))
        lay.addWidget(_label(
            "Paste a DJ mix. Each track appears as soon as it's identified, gets matched to its official "
            "audio on YouTube and goes straight into a crate in mix order, so you can rebuild the mix.", "muted"))

        top = QHBoxLayout()
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://www.youtube.com/watch?v=…  (a DJ mix)")
        self.url.returnPressed.connect(self.find_tracks)
        top.addWidget(self.url, 1)
        self.find_btn = _button("Find tracks", self.find_tracks, "primary")
        top.addWidget(self.find_btn)
        self.stop_btn = _button("Stop", self.stop)
        self.stop_btn.hide()
        top.addWidget(self.stop_btn)
        lay.addLayout(top)

        opts = QHBoxLayout()
        self.chk_auto = QCheckBox("Download each track as soon as it's found")
        self.chk_auto.setChecked(str(ov.settings.value("mix_auto", "true")).lower() not in ("false", "0"))
        self.chk_auto.toggled.connect(self._on_auto_toggled)
        opts.addWidget(self.chk_auto)
        self.chk_shazam = QCheckBox("Listen with Shazam even if the mix has a tracklist")
        self.chk_shazam.setToolTip("Use this when a tracklist is missing songs or out of order. Slower: it downloads the mix audio.")
        opts.addWidget(self.chk_shazam)
        opts.addStretch(1)
        lay.addLayout(opts)

        self.status = _label("", "status")
        self.status.setMinimumHeight(36)
        lay.addWidget(self.status)

        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.setStyleSheet(
            "QProgressBar { background: #1B1E26; border: none; border-radius: 3px; }"
            "QProgressBar::chunk { background: #FF0033; border-radius: 3px; }")
        self.bar.hide()
        lay.addWidget(self.bar)

        # "2:41 · 9 found · 8 matched · 6 in crate": the clock keeps moving, so a slow step still looks alive.
        self.summary = _label("", "muted")
        self.summary.hide()
        lay.addWidget(self.summary)
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._show_summary)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["", "TIME", "TRACK  (double-click to fix, or paste a YouTube link)", "YOUTUBE MATCH", "STATUS"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(COL_ON, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_TIME, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(COL_TRACK, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(COL_MATCH, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(COL_STATUS, 150)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.itemChanged.connect(self.on_item_changed)
        lay.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        bottom.addWidget(_label("Crate:", "muted"))
        self.crate_name = QLineEdit()
        self.crate_name.setPlaceholderText("Crate name (set from the mix's title)")
        bottom.addWidget(self.crate_name, 1)
        self.build_btn = _button("Download && build crate", self.build_crate, "primary")
        self.build_btn.setToolTip("Download every ticked, matched track that isn't in the crate yet")
        self.build_btn.setEnabled(False)
        bottom.addWidget(self.build_btn)
        self.open_btn = _button("Open folder", lambda: open_folder(self._crate_folder()))
        self.open_btn.setEnabled(False)
        bottom.addWidget(self.open_btn)
        self.pill = DraggableCratePill(self._crate_folder)
        self.pill.hide()
        bottom.addWidget(self.pill)
        lay.addLayout(bottom)

    # ---- state
    def _reset_state(self):
        self.tracks: List[Dict] = []
        self.cands: Dict[int, List[Dict]] = {}
        self._picked: Dict[int, int] = {}       # row -> chosen upload in its list
        self._dl: Dict[int, str] = {}           # row -> queued / loading / ok / error
        self._paths: Dict[int, str] = {}        # row -> downloaded file
        self._waiting: List[int] = []           # matched rows held until the name order is known
        self._reversed: Optional[bool] = None   # hand-written list reads "Song - Artist"?
        self._identifying = False
        self._crate_locked = ""
        self._note = ""
        self._source = ""
        self._mix_frac = -1.0
        self._match_batch: List[int] = []
        self._started = 0.0
        self._filling = False

    def _crate(self) -> str:
        return self._crate_locked or sanitize_crate_name(self.crate_name.text().strip()) or "Mix"

    def _crate_folder(self) -> Path:
        return get_crate_folder(self._crate(), self.ov.base_dir())

    def _ticked(self, row: int) -> bool:
        item = self.table.item(row, COL_ON)
        return bool(item) and item.checkState() == Qt.CheckState.Checked

    def _set_status(self, row: int, text: str, state: str = ""):
        item = self.table.item(row, COL_STATUS)
        if item is None:
            return
        self._filling = True
        item.setText(text)
        item.setForeground(QColor(STATE_COLORS.get(state, "#8B90A0")))
        self._filling = False

    def _searching(self, row: int):
        combo = QComboBox()
        combo.addItem("searching…")
        combo.setEnabled(False)
        self.table.setCellWidget(row, COL_MATCH, combo)

    def _busy(self) -> bool:
        return (self._identifying or bool(self._matchers) or bool(self._match_batch)
                or any(v in ("queued", "loading") for v in self._dl.values()))

    # ---- progress
    def _progress(self, frac: float):
        """frac 0..1 fills the bar; a negative value shows a moving "working…" bar."""
        self.bar.show()
        if frac < 0:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(min(1.0, frac) * 1000))

    def _show_summary(self):
        import time
        elapsed = int(time.monotonic() - self._started)
        found = len(self.tracks)
        matched = len(self.cands)
        done = sum(1 for v in self._dl.values() if v == "ok")
        failed = sum(1 for v in self._dl.values() if v == "error")
        parts = [f"{elapsed // 60}:{elapsed % 60:02d}", f"{found} found", f"{matched} matched", f"{done} in crate"]
        if failed:
            parts.append(f"{failed} failed")
        self.summary.setText("  ·  ".join(parts))

    def _update_bar(self):
        if self._identifying:
            self._progress(self._mix_frac)  # Shazam / tracklist progress through the mix
            return
        todo = [r for r in range(len(self.tracks)) if self._ticked(r) and r in self.cands and self.cands[r]]
        if todo and self.chk_auto.isChecked():
            self._progress(sum(1 for r in todo if self._dl.get(r) in ("ok", "error")) / len(todo))
        elif self._matchers:
            self._progress(len(self.cands) / max(1, len(self.tracks)))

    def _set_running(self, running: bool):
        import time
        self.find_btn.setEnabled(not running)
        self.stop_btn.setVisible(running)
        self.url.setEnabled(not running)
        self.crate_name.setEnabled(not self._crate_locked)
        if running:
            self._started = time.monotonic()
            self._clock_timer.start(1000)
            self.summary.show()
            self._show_summary()
        else:
            self._clock_timer.stop()
            self._show_summary()
            self.bar.hide()
        self._refresh_build_btn()

    def _refresh_build_btn(self):
        pending = [r for r in range(len(self.tracks))
                   if self._ticked(r) and self.cands.get(r) and self._dl.get(r) not in ("queued", "loading", "ok")]
        self.build_btn.setEnabled(bool(pending))

    # ---- 1: identify (tracks arrive one by one)
    def find_tracks(self):
        url = self.url.text().strip()
        if not url.startswith("http"):
            self.status.setText("Paste the link of a mix on YouTube (or SoundCloud / Mixcloud).")
            return
        self.stop(quiet=True)
        self._reset_state()
        self._identifying = True
        self.table.setRowCount(0)
        self.table.setColumnHidden(COL_TIME, False)
        self.pill.hide()
        self.open_btn.setEnabled(False)
        if self.crate_name.property("auto"):
            self.crate_name.clear()
        self.status.setText("Reading the mix: asking YouTube for its title, length, chapters and description…")
        self._progress(-1)
        self._set_running(True)
        w = IdentifyWorker(url, self.chk_shazam.isChecked())
        w.status.connect(self._on_identify_status)
        w.info.connect(self._on_info)
        w.track_found.connect(self.on_track_found)
        w.done.connect(self.on_identified)
        w.failed.connect(self.on_identify_failed)
        self._identify = w
        w.start()

    def _on_identify_status(self, msg: str, frac: float):
        if self.sender() is not self._identify:
            return
        self.status.setText(msg)
        self._mix_frac = frac
        self._update_bar()

    def _on_info(self, info: Dict):
        if self.sender() is not self._identify:
            return
        if not self.crate_name.text().strip() or self.crate_name.property("auto"):
            self.crate_name.setText(me.crate_name_for(info["title"]))
            self.crate_name.setProperty("auto", True)

    def on_track_found(self, t: Dict):
        if self.sender() is not self._identify:
            return
        row = len(self.tracks)
        self.tracks.append(t)
        self._filling = True
        self.table.insertRow(row)
        on = QTableWidgetItem()
        on.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
        on.setCheckState(Qt.CheckState.Checked)
        self.table.setItem(row, COL_ON, on)
        start = t.get("start")
        tm = QTableWidgetItem(me._clock(start) if start is not None else "")
        tm.setFlags(Qt.ItemFlag.ItemIsEnabled)
        tm.setForeground(QColor("#8B90A0"))
        self.table.setItem(row, COL_TIME, tm)
        self.table.setItem(row, COL_TRACK, QTableWidgetItem(f"{t['artist']} - {t['title']}" if t["artist"] else t["title"]))
        self._searching(row)
        st = QTableWidgetItem("matching…")
        st.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self.table.setItem(row, COL_STATUS, st)
        self._filling = False
        self.table.scrollToItem(on)
        self._queue_match(row)
        self._show_summary()

    def on_identify_failed(self, err: str):
        if self.sender() is not self._identify:
            return
        self._identifying = False
        if "Cancelled" in err:
            self.status.setText("Stopped.")
        elif "Shazam" in err:
            self.status.setText(err)
        else:
            self.status.setText("Couldn't read this mix. Check the link, or try again in a minute.")
        self.status.setToolTip(err)
        self._maybe_finish()

    def on_identified(self, result: Dict):
        if self.sender() is not self._identify:
            return
        self._identifying = False
        self._note = result.get("note") or ""
        self._source = result["source"]
        self.table.setColumnHidden(COL_TIME, all(t.get("start") is None for t in self.tracks))
        if not self.tracks:
            self.status.setText("No tracks found in this mix. Try ticking “Listen with Shazam”.")
        else:
            self._decide_order(final=True)
            self.status.setText(f"Found {len(self.tracks)} tracks from {SOURCES[self._source]}. "
                                + ("Matching and downloading the rest…" if self._busy() else ""))
        self._maybe_finish()

    # ---- 2: match on YouTube
    def _queue_match(self, row: int):
        """Batch rows that arrive together (a whole tracklist) into one matcher."""
        self._match_batch.append(row)
        if len(self._match_batch) == 1:
            QTimer.singleShot(0, self._flush_matches)

    def _flush_matches(self):
        rows, self._match_batch = self._match_batch, []
        jobs = [(r, self.tracks[r]["artist"], self.tracks[r]["title"], self.tracks[r].get("video_id", ""))
                for r in rows if r < len(self.tracks)]
        if jobs:
            self._match(jobs)

    def _match(self, jobs: List[tuple]):
        w = MatchWorker(jobs, self.ov.base_dir())
        w.matched.connect(self.on_matched)
        w.finished.connect(lambda w=w: self._on_match_finished(w))
        self._matchers.append(w)
        w.start()

    def _on_match_finished(self, w: MatchWorker):
        if w in self._matchers:
            self._matchers.remove(w)
        self._maybe_finish()

    def on_matched(self, row: int, cands: List[Dict]):
        if self.sender() not in self._matchers or row >= len(self.tracks):
            return
        self.cands[row] = cands
        self._picked[row] = 0
        combo = QComboBox()
        self.table.setCellWidget(row, COL_MATCH, combo)
        if not cands:
            combo.addItem("no match: double-click the track to fix the name")
            combo.setEnabled(False)
            self._set_status(row, "not found", "error")
            self._filling = True
            self.table.item(row, COL_ON).setCheckState(Qt.CheckState.Unchecked)
            self._filling = False
        else:
            for c in cands:
                mark = "" if c["confidence"] == "high" else "⚠ "
                local = " · in library" if c.get("downloaded") else ""
                combo.addItem(f"{mark}{c.get('raw_title')}  ·  {c.get('uploader') or '?'}  ·  "
                              f"{format_duration(c.get('duration') or 0)}{local}")
                combo.setItemData(combo.count() - 1, c.get("url"), Qt.ItemDataRole.ToolTipRole)
            sure = cands[0]["confidence"] == "high"
            self._set_status(row, "ready" if sure else "⚠ check match", "" if sure else "warn")
            combo.currentIndexChanged.connect(lambda i, row=row: self._on_pick(row, i))
            if self.tracks[row].get("fixed"):
                self._ready(row)
            else:
                self._waiting.append(row)
                self._decide_order()
        self._show_summary()
        self._update_bar()
        self._refresh_build_btn()

    def _decide_order(self, final: bool = False):
        """
        Hand-written tracklists may read "Song - Artist". Decide once, from the first few
        matches (or all of them, when that's all there is), then name every row the same way.
        """
        if not self._waiting:
            return
        if self._reversed is None:
            unfixed = [r for r in range(len(self.tracks)) if not self.tracks[r].get("fixed")]
            matched = [r for r in unfixed if self.cands.get(r)]
            enough = len(matched) >= min(5, len(unfixed)) and (final or not self._identifying or len(unfixed) >= 5)
            if not enough:
                return
            self._reversed = me.mix_is_reversed([(self.tracks[r], self.cands[r][0]) for r in matched])
        rows, self._waiting = self._waiting, []
        self._filling = True
        for r in rows:
            artist, title = me.names_for(self.tracks[r], self.cands[r][0], self._reversed)
            self.tracks[r].update(artist=artist, title=title, fixed=True)
            self.table.item(r, COL_TRACK).setText(f"{artist} - {title}")
        self._filling = False
        for r in rows:
            self._ready(r)

    def _ready(self, row: int):
        """A matched, correctly named row: download it now if auto-download is on."""
        if self.chk_auto.isChecked() and self._ticked(row) and self._dl.get(row) not in ("queued", "loading", "ok"):
            self._download(row)

    # ---- 3: download into the crate
    def _download(self, row: int, replace: str = ""):
        cands = self.cands.get(row) or []
        if not cands:
            return
        if not self._downloader:
            self._crate_locked = sanitize_crate_name(self.crate_name.text().strip()) or "Mix"
            self.crate_name.setText(self._crate_locked)
            self.crate_name.setProperty("auto", False)
            self.crate_name.setEnabled(False)
            d = MixDownloader(self._crate_locked, self.ov.audio_format(), self.ov.base_dir(), self.ov.mix_downloads())
            d.row_status.connect(self._on_dl_status)
            d.row_done.connect(self._on_dl_done)
            self._downloader = d
            self.pill.show()
            self.open_btn.setEnabled(True)
        picked = self._picked.get(row, 0)
        ordered = [cands[picked]] + [c for i, c in enumerate(cands) if i != picked and c["confidence"] == "high"]
        t = self.tracks[row]
        self._dl[row] = "queued"
        self._downloader.submit(row, row + 1, t["artist"] or "Unknown", t["title"], ordered, replace,
                                lookup=(t.get("artist") or "", t.get("title") or ""))
        self._update_bar()
        self._refresh_build_btn()
        if not self.stop_btn.isVisible():
            self._set_running(True)

    def _on_dl_status(self, row: int, text: str, state: str):
        if self.sender() is not self._downloader or row >= len(self.tracks):
            return
        if state == "ok" and self.cands.get(row) and self.cands[row][self._picked.get(row, 0)]["confidence"] != "high":
            text, state = text + " · ⚠ check", "warn"
        self._set_status(row, text, state)
        if state in ("loading",) or text == "queued":
            self._dl[row] = "loading" if state == "loading" else "queued"

    def _on_dl_done(self, row: int, path: str):
        if self.sender() is not self._downloader or row >= len(self.tracks):
            return
        self._dl[row] = "ok" if path else "error"
        if path:
            self._paths[row] = path
            self._write_playlists()
        self._show_summary()
        self._update_bar()
        self._maybe_finish()

    def _write_playlists(self):
        """VirtualDJ gets an ordered playlist; it's rewritten after every track so it grows with the crate."""
        if self.ov.dj_target() not in ("vdj", "both"):
            return
        folder = self._crate_folder()
        ordered = ordered_tracks(folder)
        try:
            write_virtualdj_playlist(self._crate_locked, ordered)
            write_m3u(folder / f"{self._crate_locked}.m3u", ordered)
        except OSError:
            pass

    def build_crate(self):
        """Manual mode, or anything left over: download every ticked, matched track not in the crate yet."""
        self._decide_order(final=True)
        rows = [r for r in range(len(self.tracks))
                if self._ticked(r) and self.cands.get(r) and self._dl.get(r) not in ("queued", "loading", "ok")]
        if not rows:
            self.status.setText("Nothing to download: tick at least one matched track.")
            return
        for r in rows:
            self._download(r)
        self.status.setText(f"Downloading {len(rows)} tracks into “{self._crate_locked}”, 3 at a time…")

    # ---- edits while it runs
    def _on_pick(self, row: int, index: int):
        """Another upload picked: use it, and swap the file if this track was already downloaded."""
        self._picked[row] = max(0, index)
        if self._dl.get(row) == "ok":
            self._download(row, replace=self._paths.get(row, ""))
        elif self._dl.get(row) == "error":
            self._download(row)
        else:
            self._set_status(row, "ready (picked)", "")

    def _on_auto_toggled(self, on: bool):
        self.ov.settings.setValue("mix_auto", on)
        if on:
            for r in range(len(self.tracks)):
                if self.cands.get(r) and self.tracks[r].get("fixed"):
                    self._ready(r)

    def on_item_changed(self, item: QTableWidgetItem):
        if self._filling:
            return
        row = item.row()
        if item.column() == COL_ON:
            if self._ticked(row) and self.cands.get(row) and self.tracks[row].get("fixed"):
                self._ready(row)
            self._refresh_build_btn()
            self._update_bar()
            return
        if item.column() != COL_TRACK:
            return
        text = item.text().strip()
        if text.startswith("http"):
            artist, title = "", text
        else:
            parsed = me.parse_track_line(text, start=0) or {"artist": "", "title": text}
            artist, title = parsed["artist"], parsed["title"]
        self.tracks[row].update(artist=artist, title=title, fixed=True)  # the user's spelling wins
        self.tracks[row].pop("video_id", None)
        self.cands.pop(row, None)
        if self._dl.get(row) == "ok":
            Path(self._paths.pop(row, "")).unlink(missing_ok=True)  # it was the wrong song
            self._dl.pop(row, None)
        self._searching(row)
        self._filling = True
        self.table.item(row, COL_ON).setCheckState(Qt.CheckState.Checked)
        self._filling = False
        self._set_status(row, "matching…", "loading")
        if not self.stop_btn.isVisible():
            self._set_running(True)
        self._match([(row, artist, title, "")])

    # ---- end
    def _maybe_finish(self):
        if self._busy():
            return
        self._set_running(False)
        ok = sum(1 for v in self._dl.values() if v == "ok")
        failed = sum(1 for v in self._dl.values() if v == "error")
        unsure = sum(1 for r, c in self.cands.items() if c and c[self._picked.get(r, 0)]["confidence"] != "high")
        if not self.tracks:
            return
        parts = [f"Found {len(self.tracks)} tracks from {SOURCES.get(self._source, 'the mix')}."]
        if ok:
            where = {"serato": "Serato (Crates → YouTube)", "vdj": "VirtualDJ (Lists & Advice → Playlists)",
                     "both": "Serato's crates and VirtualDJ's playlists"}[self.ov.dj_target()]
            parts.append(f"{ok} in “{self._crate_locked}”, numbered in mix order: find it in {where}.")
        elif not self.chk_auto.isChecked():
            parts.append("Untick anything you don't want, then Download & build crate.")
        if failed:
            parts.append(f"{failed} couldn't be downloaded (see STATUS).")
        if unsure:
            parts.append(f"{unsure} marked ⚠: if one is the wrong song, pick another upload and it's replaced.")
        self.status.setText(" ".join(parts) + (f"\n{self._note}" if self._note else ""))
        if ok:
            self.ov.refresh_crates()

    def stop(self, quiet: bool = False):
        for w in [self._identify, *self._matchers]:
            if w and w.isRunning():
                w.cancel()
        if self._downloader:
            self._downloader.cancel()
            self._downloader = None
        self._matchers = []
        self._identifying = False
        for r, v in list(self._dl.items()):
            if v in ("queued", "loading"):
                self._dl[r] = "error"
                self._set_status(r, "stopped", "error")
        if not quiet:
            self.status.setText("Stopped. Tracks already in the crate stay there.")
            self._set_running(False)


# ---------------------------------------------------------------- Crates page

class CratesPage(QWidget):
    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)
        lay.addWidget(_label("Crates", "h1"))
        lay.addWidget(_label("Drag a track onto a deck, or drag the crate badge into Serato's crate list or VirtualDJ.", "muted"))

        body = QHBoxLayout()
        self.crates = QListWidget()
        self.crates.setFixedWidth(230)
        self.crates.currentTextChanged.connect(self.show_crate)
        body.addWidget(self.crates)

        right = QVBoxLayout()
        self.title = _label("", "h1")
        self.title.setStyleSheet("font-size: 15px;")
        right.addWidget(self.title)
        actions = QHBoxLayout()
        actions.addWidget(_button("Download into this crate", self.make_active))
        actions.addWidget(_button("Open folder", lambda: open_folder(self._folder())))
        actions.addWidget(DraggableCratePill(self._folder))
        actions.addStretch(1)
        right.addLayout(actions)
        self.tracks = ResultsList()
        self.tracks.track_drag_completed.connect(self.on_drag)
        right.addWidget(self.tracks, 1)
        body.addLayout(right, 1)
        lay.addLayout(body, 1)

    def _folder(self) -> Path:
        return get_crate_folder(self.crates.currentItem().text() if self.crates.currentItem() else "YouTube",
                                self.ov.base_dir())

    def refresh(self):
        current = self.crates.currentItem().text() if self.crates.currentItem() else self.ov.active_crate()
        self.crates.blockSignals(True)
        self.crates.clear()
        names = list_crates(self.ov.base_dir())
        self.crates.addItems(names)
        self.crates.blockSignals(False)
        found = self.crates.findItems(current, Qt.MatchFlag.MatchExactly)
        self.crates.setCurrentItem(found[0] if found else self.crates.item(0))

    def show_crate(self, name: str):
        if not name:
            return
        folder = self._folder()
        order = {str(p.resolve()): i for i, p in enumerate(ordered_tracks(folder))}
        items = [t for t in read_local_youtube_tracks(folder) if t["file_path"] in order]
        items.sort(key=lambda t: order[t["file_path"]])
        active = " · downloads go here" if name == self.ov.active_crate() else ""
        self.title.setText(f"{name}  ({len(items)} tracks){active}")
        self.tracks.clear()
        width = max(FULL_ROW_W, self.tracks.viewport().width() - 12)
        for t in items:
            li = QListWidgetItem(self.tracks)
            li.setSizeHint(QSize(width, ROW_H))
            self.tracks.setItemWidget(li, ResultRow(t, width))

    def make_active(self):
        if self.crates.currentItem():
            self.ov.set_active_crate(self.crates.currentItem().text())
            self.show_crate(self.crates.currentItem().text())

    def on_drag(self, data: Dict):
        if self.ov.focus_dj_on_drop():
            QTimer.singleShot(60, lambda: focus_window_under_cursor(DJ_APPS.get(self.ov.dj_target(), MAC_DJ_APPS)))

    def showEvent(self, e):
        self.refresh()
        super().showEvent(e)


# ---------------------------------------------------------------- Settings page

class SettingsPage(QWidget):
    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        s = ov.settings
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(14)
        lay.addWidget(_label("Settings", "h1"))

        def row(label: str, *widgets, stretch_first=True):
            r = QHBoxLayout()
            lbl = _label(label, "muted")
            lbl.setFixedWidth(130)
            r.addWidget(lbl)
            for i, w in enumerate(widgets):
                r.addWidget(w, 1 if (i == 0 and stretch_first) else 0)
            lay.addLayout(r)

        self.dj = QComboBox()
        self.dj.addItem("Serato DJ and VirtualDJ", "both")
        self.dj.addItem("Serato DJ (Pro / Lite)", "serato")
        self.dj.addItem("VirtualDJ", "vdj")
        self.dj.currentIndexChanged.connect(lambda _i: s.setValue("dj_target", self.dj.currentData()))
        row("DJ software", self.dj)
        lay.addWidget(_label(
            "Serato gets a crate for every folder (Crates → YouTube). VirtualDJ sees the folders, and mix crates also get "
            "an ordered playlist in VirtualDJ's Playlists. After a deck drop the app hands focus back to this DJ app.", "muted"))

        self.fmt = QComboBox()
        self.fmt.addItem("M4A — 320 kbps AAC (best for Serato & VDJ)", "m4a")
        self.fmt.addItem("MP3 — 320 kbps CBR", "mp3")
        self.fmt.addItem("FLAC — lossless", "flac")
        self.fmt.addItem("WAV — lossless, uncompressed", "wav")
        self.fmt.currentIndexChanged.connect(lambda _i: s.setValue("audio_format", self.fmt.currentData()))
        row("Audio quality", self.fmt)

        self.parallel = QComboBox()
        for n in (2, 3, 4, 6, 8):
            self.parallel.addItem(f"{n} at a time" + ("  (default)" if n == 3 else ""), n)
        self.parallel.currentIndexChanged.connect(lambda _i: s.setValue("mix_downloads", self.parallel.currentData()))
        row("Mix downloads", self.parallel)
        lay.addWidget(_label(
            "How many Mix → Crate tracks download at once. More is faster on a fast connection, but YouTube may "
            "refuse some downloads when too many run together (they fall back to another upload). "
            "Applies to the next mix.", "muted"))

        self.folder = QLineEdit()
        self.folder.setReadOnly(True)
        row("Music folder", self.folder, _button("Browse…", self.browse), _button("Open", lambda: open_folder(ov.base_dir())))

        self.signin = QComboBox()
        self.signin.addItem("Off", "")
        for name in (("Safari", "Chrome", "Firefox", "Brave", "Edge") if IS_MAC else ("Chrome", "Edge", "Firefox", "Brave")):
            self.signin.addItem(name, name.lower())
        self.signin.currentIndexChanged.connect(self._signin_changed)
        row("YouTube sign-in", self.signin)
        lay.addWidget(_label(
            "Age-restricted songs need a signed-in YouTube. Pick the browser you're signed in to YouTube with and the "
            "app uses that sign-in only for those songs. "
            + ("macOS may ask to allow access to the browser's saved passwords (Chrome / Brave / Edge), or Safari "
               "needs Full Disk Access for this app." if IS_MAC else
               "Close Chrome / Edge first if it says the cookie database is locked."), "muted"))

        self.chk_clear = QCheckBox("Clear the search box after a deck drop")
        self.chk_clear.toggled.connect(lambda v: s.setValue("clear_search_on_drop", v))
        self.chk_focus = QCheckBox("Hand focus back to the DJ app after a deck drop")
        self.chk_focus.toggled.connect(lambda v: s.setValue("focus_dj_on_drop", v))
        self.chk_start = QCheckBox(STARTUP_LABEL)
        self.chk_start.toggled.connect(ov.on_startup_toggled)
        for c in (self.chk_clear, self.chk_focus, self.chk_start):
            lay.addWidget(c)
        lay.addStretch(1)

    def _signin_changed(self, _i: int):
        browser = self.signin.currentData() or ""
        self.ov.settings.setValue("cookies_browser", browser)
        yt_engine.COOKIES_BROWSER = browser

    def browse(self):
        chosen = QFileDialog.getExistingDirectory(self, "Select the music download folder", str(self.ov.base_dir()))
        if chosen:
            self.ov.settings.setValue("base_dir", chosen)
            self.folder.setText(chosen)
            self.ov.refresh_crates()

    def showEvent(self, e):
        for combo, value in ((self.dj, self.ov.dj_target()), (self.fmt, self.ov.audio_format()),
                             (self.parallel, self.ov.mix_downloads()),
                             (self.signin, yt_engine.COOKIES_BROWSER)):
            combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(value)))
            combo.blockSignals(False)
        self.folder.setText(str(self.ov.base_dir()))
        for chk, value in ((self.chk_clear, self.ov.clear_search_on_drop()),
                           (self.chk_focus, self.ov.focus_dj_on_drop()),
                           (self.chk_start, is_startup_enabled())):
            chk.blockSignals(True)
            chk.setChecked(value)
            chk.blockSignals(False)
        super().showEvent(e)


# ---------------------------------------------------------------- window

class MainWindow(QWidget):
    PAGES = ("Search", "Mix → Crate", "Crates", "Settings")

    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        self.setObjectName("full")
        self.setWindowTitle("Serato YouTube")
        self.setWindowIcon(ov.app_icon)
        self.setStyleSheet(FULL_STYLE)
        self.setMinimumSize(980, 640)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        side = QVBoxLayout()
        side.setContentsMargins(0, 0, 0, 0)
        brand = QLabel("  ▶  Serato YouTube")
        brand.setStyleSheet("background:#0C0D10; color:#FF0033; font-size:15px; font-weight:800; padding:16px 8px 6px 8px;")
        side.addWidget(brand)
        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(190)
        self.nav.addItems(self.PAGES)
        side.addWidget(self.nav, 1)
        compact = _button("⤡  Compact bar", lambda: ov.switch_mode("compact"))
        compact.setToolTip("Switch to the small always-on-top bar that sits over Serato / VirtualDJ")
        compact.setStyleSheet("margin: 10px;")
        side.addWidget(compact)
        side_w = QWidget()
        side_w.setStyleSheet("background:#0C0D10;")
        side_w.setLayout(side)
        root.addWidget(side_w)

        self.search_page = SearchPage(ov)
        self.mix_page = MixPage(ov)
        self.crates_page = CratesPage(ov)
        self.settings_page = SettingsPage(ov)
        self.stack = QStackedWidget()
        for page in (self.search_page, self.mix_page, self.crates_page, self.settings_page):
            self.stack.addWidget(page)
        root.addWidget(self.stack, 1)

        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.setCurrentRow(0)
        geo = ov.settings.value("full_geometry")
        if geo:
            self.restoreGeometry(geo)
        else:
            self.resize(1100, 720)

    def show_page(self, name: str):
        self.nav.setCurrentRow(self.PAGES.index(name))

    def show_and_focus(self):
        self.show()
        self.raise_()
        self.activateWindow()
        if self.stack.currentWidget() is self.search_page:
            self.search_page.search.setFocus()

    def closeEvent(self, e):
        self.ov.settings.setValue("full_geometry", self.saveGeometry())
        if not self.ov._force_quit:
            e.ignore()
            self.hide()  # keeps running in the menu bar / tray, like the compact bar
        else:
            super().closeEvent(e)
