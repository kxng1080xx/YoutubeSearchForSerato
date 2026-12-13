"""
Full window: Search, Mix → Crate, Crates and Settings in one place.
The compact always-on-top bar (app.Overlay) is the other mode; both share settings.
"""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QProgressBar,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
)

import mix_engine as me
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
                lambda: self._cancel))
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

    def _one(self, artist: str, title: str) -> List[Dict]:
        text = f"{artist} - {title}" if artist else title
        if text.startswith("http"):  # a pasted YouTube link: use exactly that video
            return [dict(c, score=99, confidence="high") for c in search_youtube(text, base_dir=self.base_dir)[:1]]
        return me.match_track(artist, title, self.base_dir)

    def run(self):
        with ThreadPoolExecutor(4) as pool:
            futures = {pool.submit(self._one, a, t): row for row, a, t in self.jobs}
            for f in as_completed(futures):
                if self._cancel:
                    break
                try:
                    cands = f.result()
                except Exception:
                    cands = []
                self.matched.emit(futures[f], cands)


class BuildWorker(QThread):
    """Downloads the chosen matches as "01 - Artist - Title" into one crate, in mix order."""

    row_status = pyqtSignal(int, str, str)  # row, text, state: loading / ok / error
    done = pyqtSignal(int, int, str)        # ok, failed, crate folder

    def __init__(self, jobs: List[tuple], crate: str, audio_format: str, base_dir: Path, dj_target: str):
        super().__init__()
        self.jobs, self.crate, self.audio_format = jobs, crate, audio_format
        self.base_dir, self.dj_target, self._cancel = base_dir, dj_target, False

    def cancel(self):
        self._cancel = True

    def run(self):
        width = 3 if len(self.jobs) > 99 else 2
        paths: Dict[int, Path] = {}

        def one(job):
            row, number, artist, title, cands = job
            error = ""
            # The picked upload first; if YouTube refuses it (age-restricted, removed,
            # blocked here), fall back to the next best matches.
            for attempt, cand in enumerate(cands[:3]):
                if self._cancel:
                    self.row_status.emit(row, "stopped", "error")
                    return
                try:
                    note = "" if attempt == 0 else f" (upload {attempt + 1})"
                    self.row_status.emit(row, "0%" + note, "loading")
                    path = download_youtube_track(
                        dict(cand, artist=artist, title=title),
                        progress_callback=lambda pct, _m: self.row_status.emit(row, f"{pct:.0f}%{note}", "loading"),
                        target_crate=self.crate,
                        audio_format=self.audio_format,
                        base_dir=self.base_dir,
                        file_stem=f"{number:0{width}d} - {artist} - {title}",
                        track_number=number,
                    )
                    paths[number] = Path(path)
                    self.row_status.emit(row, "✓ in crate" + (" (another upload)" if attempt else ""), "ok")
                    return
                except Exception as e:
                    error = str(e)
            reason = "age-restricted" if "age" in error.lower() else "unavailable" if "unavailable" in error.lower() else error[:50]
            self.row_status.emit(row, f"failed: {reason}", "error")

        with ThreadPoolExecutor(3) as pool:
            list(pool.map(one, self.jobs))

        folder = get_crate_folder(self.crate, self.base_dir)
        ordered = [paths[n] for n in sorted(paths)]
        if ordered and self.dj_target in ("vdj", "both"):
            try:
                write_virtualdj_playlist(self.crate, ordered)
                write_m3u(folder / f"{self.crate}.m3u", ordered)
            except OSError:
                pass
        self.done.emit(len(paths), len(self.jobs) - len(paths), str(folder))


COL_ON, COL_TIME, COL_TRACK, COL_MATCH, COL_STATUS = range(5)
STATE_COLORS = {"loading": "#FBBF24", "ok": "#34D399", "error": "#F87171", "warn": "#FBBF24", "": "#8B90A0"}


class MixPage(QWidget):
    def __init__(self, ov):
        super().__init__()
        self.ov = ov
        self.tracks: List[Dict] = []
        self.cands: Dict[int, List[Dict]] = {}
        self._identify: Optional[IdentifyWorker] = None
        self._matchers: List[MatchWorker] = []
        self._build: Optional[BuildWorker] = None
        self._filling = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)
        lay.addWidget(_label("Mix → Crate", "h1"))
        lay.addWidget(_label(
            "Paste a DJ mix. The app finds every track in it, picks the official audio on YouTube "
            "and downloads them into a crate in the same order, so you can rebuild the mix.", "muted"))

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

        self.chk_shazam = QCheckBox("Listen with Shazam even if the mix has a tracklist")
        self.chk_shazam.setToolTip("Use this when a tracklist is missing songs or out of order. Slower: it downloads the mix audio.")
        lay.addWidget(self.chk_shazam)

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

        # "Step 1 of 3 · Reading the mix · 0:12": the clock keeps moving so a slow step still looks alive.
        self.step_lbl = _label("", "muted")
        self.step_lbl.hide()
        lay.addWidget(self.step_lbl)
        self._step = ""
        self._started = 0.0
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._show_step)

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
        self.table.setColumnWidth(COL_STATUS, 130)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.itemChanged.connect(self.on_item_changed)
        lay.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        bottom.addWidget(_label("Crate:", "muted"))
        self.crate_name = QLineEdit()
        self.crate_name.setPlaceholderText("Crate name")
        bottom.addWidget(self.crate_name, 1)
        self.build_btn = _button("Download && build crate", self.build_crate, "primary")
        self.build_btn.setEnabled(False)
        bottom.addWidget(self.build_btn)
        self.open_btn = _button("Open folder", lambda: open_folder(self._crate_folder()))
        self.open_btn.setEnabled(False)
        bottom.addWidget(self.open_btn)
        self.pill = DraggableCratePill(self._crate_folder)
        self.pill.hide()
        bottom.addWidget(self.pill)
        lay.addLayout(bottom)

    # ---- helpers
    def _crate(self) -> str:
        return sanitize_crate_name(self.crate_name.text().strip()) or "Mix"

    def _crate_folder(self) -> Path:
        return get_crate_folder(self._crate(), self.ov.base_dir())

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

    def _progress(self, frac: float):
        """frac 0..1 fills the bar; a negative value shows a moving "working…" bar."""
        self.bar.show()
        if frac < 0:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(min(1.0, frac) * 1000))

    STEPS = ("Reading the mix", "Finding each track on YouTube", "Downloading into the crate")

    def _set_step(self, n: int):
        """n = 1..3 starts that step's clock; 0 hides the step line."""
        import time
        if not n:
            self._clock_timer.stop()
            self.step_lbl.hide()
            return
        self._step = f"Step {n} of 3 · {self.STEPS[n - 1]}"
        self._started = time.monotonic()
        self._clock_timer.start(1000)
        self._show_step()
        self.step_lbl.show()

    def _show_step(self):
        import time
        elapsed = int(time.monotonic() - self._started)
        self.step_lbl.setText(f"{self._step} · {elapsed // 60}:{elapsed % 60:02d}")

    def _on_identify_status(self, msg: str, frac: float):
        self.status.setText(msg)
        self._progress(frac)

    def _busy(self, busy: bool):
        self.find_btn.setEnabled(not busy)
        self.stop_btn.setVisible(busy)
        self.url.setEnabled(not busy)
        self.build_btn.setEnabled(not busy and bool(self.tracks))
        if not busy:
            self.bar.hide()
            self._set_step(0)

    # ---- step 1: identify
    def find_tracks(self):
        url = self.url.text().strip()
        if not url.startswith("http"):
            self.status.setText("Paste the link of a mix on YouTube (or SoundCloud / Mixcloud).")
            return
        self.table.setRowCount(0)
        self.tracks, self.cands = [], {}
        self.pill.hide()
        self.open_btn.setEnabled(False)
        self._busy(True)
        self.status.setText("Reading the mix: asking YouTube for its title, length, chapters and description…")
        self._progress(-1)
        self._set_step(1)
        w = IdentifyWorker(url, self.chk_shazam.isChecked())
        w.status.connect(self._on_identify_status)
        w.done.connect(self.on_identified)
        w.failed.connect(self.on_identify_failed)
        self._identify = w
        w.start()

    def on_identify_failed(self, err: str):
        self._busy(False)
        if "Cancelled" in err:
            self.status.setText("Stopped.")
        elif "Shazam" in err:
            self.status.setText(err)
        else:
            self.status.setText("Couldn't read this mix. Check the link, or try again in a minute.")
        self.status.setToolTip(err)

    def on_identified(self, result: Dict):
        info, tracks = result["info"], result["tracks"]
        self.tracks = tracks
        if not self.crate_name.text().strip() or self.crate_name.property("auto"):
            self.crate_name.setText(me.crate_name_for(info["title"]))
            self.crate_name.setProperty("auto", True)
        if not tracks:
            self._busy(False)
            self.status.setText("No tracks found in this mix. Try ticking “Listen with Shazam”.")
            return
        source = {"chapters": "the video's chapters", "description": "the tracklist in the description",
                  "comments": "a tracklist in the comments", "Shazam": "Shazam"}[result["source"]]
        self._found_from = f"Found {len(tracks)} tracks from {source}."
        self.status.setText(f"{self._found_from} Searching YouTube for the official audio of each one…")
        self._progress(0)
        self._set_step(2)

        self.table.setColumnHidden(COL_TIME, all(t.get("start") is None for t in tracks))
        self._filling = True
        self.table.setRowCount(len(tracks))
        for row, t in enumerate(tracks):
            on = QTableWidgetItem()
            on.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            on.setCheckState(Qt.CheckState.Checked)
            self.table.setItem(row, COL_ON, on)
            tm = QTableWidgetItem(format_duration(t["start"]) if t.get("start") else ("0:00" if t.get("start") == 0 else ""))
            tm.setFlags(Qt.ItemFlag.ItemIsEnabled)
            tm.setForeground(QColor("#8B90A0"))
            self.table.setItem(row, COL_TIME, tm)
            name = f"{t['artist']} - {t['title']}" if t["artist"] else t["title"]
            self.table.setItem(row, COL_TRACK, QTableWidgetItem(name))
            self._searching(row)
            st = QTableWidgetItem("")
            st.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(row, COL_STATUS, st)
        self._filling = False
        self._match([(row, t["artist"], t["title"]) for row, t in enumerate(tracks)])

    # ---- step 2: match on YouTube
    def _match(self, jobs: List[tuple]):
        w = MatchWorker(jobs, self.ov.base_dir())
        w.matched.connect(self.on_matched)
        w.finished.connect(lambda w=w: self._on_match_finished(w))
        self._matchers.append(w)
        w.start()

    def _on_match_finished(self, w: MatchWorker):
        if w in self._matchers:
            self._matchers.remove(w)
        if not self._matchers and not (self._build and self._build.isRunning()):
            self._busy(False)
            self._fix_names()
            n = sum(1 for r in range(self.table.rowCount()) if self.cands.get(r))
            unsure = sum(1 for r in range(self.table.rowCount())
                         if self.cands.get(r) and self.cands[r][0]["confidence"] != "high")
            msg = f"{n} of {self.table.rowCount()} tracks matched."
            if unsure:
                msg += f" {unsure} marked ⚠ need a look: pick another upload from the list, or fix the name."
            self.status.setText(msg + " Untick anything you don't want, then Download & build crate.")

    def _fix_names(self):
        """Show the names the files will get: "Song - Artist" tracklists are turned round."""
        rows = [r for r in range(self.table.rowCount()) if self.cands.get(r) and not self.tracks[r].get("fixed")]
        reversed_mix = me.mix_is_reversed([(self.tracks[r], self.cands[r][0]) for r in rows])
        self._filling = True
        for r in rows:
            artist, title = me.names_for(self.tracks[r], self.cands[r][0], reversed_mix)
            self.tracks[r].update(artist=artist, title=title, fixed=True)
            self.table.item(r, COL_TRACK).setText(f"{artist} - {title}")
        self._filling = False

    def on_matched(self, row: int, cands: List[Dict]):
        self.cands[row] = cands
        total = self.table.rowCount()
        if total:
            self._progress(len(self.cands) / total)
            if len(self.cands) < total:
                track = self.tracks[row]
                name = f"{track['artist']} - {track['title']}" if track.get("artist") else track.get("title", "")
                self.status.setText(f"{getattr(self, '_found_from', '')} Matched {len(self.cands)} of {total} "
                                    f"on YouTube (just did: {name[:60]})…")
        combo = QComboBox()
        self.table.setCellWidget(row, COL_MATCH, combo)
        if not cands:
            combo.addItem("no match: double-click the track to fix the name")
            combo.setEnabled(False)
            self._set_status(row, "not found", "error")
            self.table.item(row, COL_ON).setCheckState(Qt.CheckState.Unchecked)
            return
        for c in cands:
            mark = "" if c["confidence"] == "high" else "⚠ "
            local = " · in library" if c.get("downloaded") else ""
            combo.addItem(f"{mark}{c.get('raw_title')}  ·  {c.get('uploader') or '?'}  ·  {format_duration(c.get('duration') or 0)}{local}")
            combo.setItemData(combo.count() - 1, c.get("url"), Qt.ItemDataRole.ToolTipRole)
        combo.setEnabled(True)
        sure = cands[0]["confidence"] == "high"
        self._set_status(row, "ready" if sure else "⚠ check match", "" if sure else "warn")
        combo.currentIndexChanged.connect(lambda _i, row=row: self._set_status(row, "ready (picked)", ""))

    def on_item_changed(self, item: QTableWidgetItem):
        if self._filling or item.column() != COL_TRACK:
            return
        text = item.text().strip()
        row = item.row()
        if text.startswith("http"):
            artist, title = "", text
        else:
            parsed = me.parse_track_line(text, start=0) or {"artist": "", "title": text}
            artist, title = parsed["artist"], parsed["title"]
        self.tracks[row].update(artist=artist, title=title, fixed=True)  # the user's spelling wins
        self.cands.pop(row, None)
        self._searching(row)
        self.table.item(row, COL_ON).setCheckState(Qt.CheckState.Checked)
        self._set_status(row, "searching…", "loading")
        self._busy(True)
        self._match([(row, artist, title)])

    # ---- step 3: download into a crate
    def build_crate(self):
        jobs = []
        for row in range(self.table.rowCount()):
            cands = self.cands.get(row)
            if self.table.item(row, COL_ON).checkState() != Qt.CheckState.Checked or not cands:
                continue
            combo = self.table.cellWidget(row, COL_MATCH)
            picked = max(0, combo.currentIndex()) if isinstance(combo, QComboBox) else 0
            ordered = [cands[picked]] + [c for i, c in enumerate(cands) if i != picked and c["confidence"] == "high"]
            t = self.tracks[row]
            artist, title = (t["artist"], t["title"]) if t.get("artist") else me.names_for(t, ordered[0])
            jobs.append((row, len(jobs) + 1, artist, title, ordered))
        if not jobs:
            self.status.setText("Nothing to download: tick at least one matched track.")
            return
        crate = self._crate()
        self.crate_name.setText(crate)
        self.crate_name.setProperty("auto", False)
        self._busy(True)
        self.status.setText(f"Downloading {len(jobs)} tracks into the crate “{crate}”…")
        self._build_pct = {job[0]: 0.0 for job in jobs}
        self._build_crate_name = crate
        self._progress(0)
        self._set_step(3)
        w = BuildWorker(jobs, crate, self.ov.audio_format(), self.ov.base_dir(), self.ov.dj_target())
        w.row_status.connect(self._on_build_status)
        w.done.connect(self.on_built)
        self._build = w
        w.start()

    def _on_build_status(self, row: int, text: str, state: str):
        self._set_status(row, text, state)
        if state == "loading":
            m = re.match(r"(\d+)%", text)
            pct = float(m.group(1)) if m else 0.0
        else:
            pct = 100.0  # finished, or failed: either way this track is done
        self._build_pct[row] = pct
        self._progress(sum(self._build_pct.values()) / (100.0 * len(self._build_pct)))
        done = sum(1 for v in self._build_pct.values() if v >= 100)
        total = len(self._build_pct)
        if done < total:
            self.status.setText(f"Downloading into “{self._build_crate_name}”: {done} of {total} tracks done, "
                                f"3 at a time. Each one is saved as 320 kbps audio with tags and cover art…")

    def on_built(self, ok: int, failed: int, folder: str):
        self._busy(False)
        target = self.ov.dj_target()
        where = {"serato": "Serato (Crates → YouTube → this crate)",
                 "vdj": "VirtualDJ (Lists & Advice → Playlists, or this folder)",
                 "both": "Serato's crates and VirtualDJ's playlists"}[target]
        msg = f"Done: {ok} tracks in “{Path(folder).name}”, numbered in mix order. Find it in {where}."
        if failed:
            msg += f" {failed} failed (see STATUS)."
        self.status.setText(msg)
        self.open_btn.setEnabled(True)
        self.pill.show()
        self.ov.refresh_crates()

    def stop(self):
        for w in [self._identify, self._build, *self._matchers]:
            if w and w.isRunning():
                w.cancel()
        self.status.setText("Stopping…")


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

        self.folder = QLineEdit()
        self.folder.setReadOnly(True)
        row("Music folder", self.folder, _button("Browse…", self.browse), _button("Open", lambda: open_folder(ov.base_dir())))

        self.chk_clear = QCheckBox("Clear the search box after a deck drop")
        self.chk_clear.toggled.connect(lambda v: s.setValue("clear_search_on_drop", v))
        self.chk_focus = QCheckBox("Hand focus back to the DJ app after a deck drop")
        self.chk_focus.toggled.connect(lambda v: s.setValue("focus_dj_on_drop", v))
        self.chk_start = QCheckBox(STARTUP_LABEL)
        self.chk_start.toggled.connect(ov.on_startup_toggled)
        for c in (self.chk_clear, self.chk_focus, self.chk_start):
            lay.addWidget(c)
        lay.addStretch(1)

    def browse(self):
        chosen = QFileDialog.getExistingDirectory(self, "Select the music download folder", str(self.ov.base_dir()))
        if chosen:
            self.ov.settings.setValue("base_dir", chosen)
            self.folder.setText(chosen)
            self.ov.refresh_crates()

    def showEvent(self, e):
        for combo, value in ((self.dj, self.ov.dj_target()), (self.fmt, self.ov.audio_format())):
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
