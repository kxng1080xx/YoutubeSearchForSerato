"""Shared pieces of the compact bar and the full window: helpers, workers, result rows."""

import ctypes
import os
import subprocess
import sys

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

if IS_WIN:
    import ctypes.wintypes
from pathlib import Path
from typing import Dict, List, Optional

from PyQt6.QtCore import (
    QAbstractNativeEventFilter,
    QMimeData,
    QPoint,
    QPointF,
    QSettings,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QDrag,
    QFont,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from serato_crate import (
    MUSIC_DIR,
    YOUTUBE_DIR,
    clean_youtube_artist_title,
    create_crate,
    ensure_directories,
    get_crate_folder,
    list_crates,
    sync_youtube_crate,
    tag_audio_file,
)
from yt_engine import FFMPEG_EXE, download_youtube_track, sanitize_filename, search_youtube, suggest_next


WIDTH = 480
ROW_H = 46
MAX_ROWS = 7

HOTKEY_ID = 0x5359
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
VK_Y = 0x59
HWND_BROADCAST = 0xFFFF
ERROR_ALREADY_EXISTS = 183

WM_SHOW_OVERLAY = ctypes.windll.user32.RegisterWindowMessageW("SeratoYouTubeOverlay_Show") if IS_WIN else 0
_MUTEX_HANDLE = None

STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_REG_NAME = "SeratoYouTube"

MAC_LAUNCH_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.seratoyoutube.overlay.plist"
MAC_DJ_APPS = ("Serato DJ Pro", "Serato DJ Lite", "VirtualDJ")

HOTKEY_LABEL = "Ctrl+Shift+Y" if IS_WIN else "menu-bar icon"
STARTUP_LABEL = "Run at Windows Startup" if IS_WIN else "Open at Login"


def open_folder(path: Path):
    subprocess.Popen(["explorer" if IS_WIN else "open", str(path)])


# ---------------------------------------------------------------- helpers

def create_app_pixmap(size: int = 64) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QBrush(QColor("#14161B")))
    p.setPen(QPen(QColor("#FF0033"), max(2, size // 14)))
    m = size // 12
    p.drawRoundedRect(m, m, size - 2 * m, size - 2 * m, size // 4, size // 4)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(QColor("#FF0033")))
    cx, cy, r = size / 2.0, size / 2.0, size * 0.24
    p.drawPolygon(QPolygonF([
        QPointF(cx - r * 0.65, cy - r * 0.85),
        QPointF(cx - r * 0.65, cy + r * 0.85),
        QPointF(cx + r * 0.95, cy),
    ]))
    p.end()
    return pix


def create_app_icon() -> QIcon:
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64, 128):
        icon.addPixmap(create_app_pixmap(sz))
    return icon


def focus_window_under_cursor(apps=MAC_DJ_APPS) -> bool:
    """
    Bring the top-level window under the mouse (Serato / VirtualDJ) to the
    foreground so keyboard shortcuts work immediately after a deck drop.
    """
    if IS_MAC:
        # No window-under-cursor API without Accessibility permission, so
        # activate whichever DJ app is running. `open -a` needs no permission.
        for name in apps:
            if subprocess.run(["pgrep", "-xq", name]).returncode == 0:
                subprocess.Popen(["open", "-a", name])
                return True
        return False
    if not IS_WIN:
        return False

    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
    user32.WindowFromPoint.restype = ctypes.wintypes.HWND
    user32.GetAncestor.argtypes = [ctypes.wintypes.HWND, ctypes.c_uint]
    user32.GetAncestor.restype = ctypes.wintypes.HWND

    pt = ctypes.wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return False
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return False
    root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
    if not root:
        return False

    pid = ctypes.wintypes.DWORD()
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    if pid.value == os.getpid():
        return False

    if user32.SetForegroundWindow(root):
        return True
    VK_MENU, KEYUP = 0x12, 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYUP, 0)
    if user32.SetForegroundWindow(root):
        return True

    user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_thread = user32.GetWindowThreadProcessId(root, None)
    me = ctypes.windll.kernel32.GetCurrentThreadId()
    attached = []
    for t in {fg_thread, target_thread} - {0, me}:
        if user32.AttachThreadInput(me, t, True):
            attached.append(t)
    try:
        user32.BringWindowToTop(root)
        ok = bool(user32.SetForegroundWindow(root))
        user32.SetFocus(root)
    finally:
        for t in attached:
            user32.AttachThreadInput(me, t, False)
    return ok


def format_duration(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def seed_existing_music_tracks(base_dir: Optional[Path] = None) -> int:
    """Copy/convert loose YouTube .m4a/.opus files in ~/Music into the YouTube folder."""
    root = ensure_directories(base_dir)
    count = 0
    for f in MUSIC_DIR.glob("*"):
        if not f.is_file() or f.suffix.lower() not in (".m4a", ".opus"):
            continue
        artist, title = clean_youtube_artist_title(f.stem)
        dest = root / (sanitize_filename(f"{artist} - {title}") + ".m4a")
        if dest.exists():
            continue
        try:
            if f.suffix.lower() == ".m4a":
                import shutil
                shutil.copy2(f, dest)
            elif FFMPEG_EXE:
                subprocess.run(
                    [FFMPEG_EXE, "-y", "-i", str(f), "-vn", "-c:a", "aac", "-b:a", "320k", str(dest)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                continue
            tag_audio_file(dest, artist=artist, title=title, album="YouTube")
            count += 1
        except Exception:
            pass
    sync_youtube_crate("YouTube", base_dir=root)
    return count


def _startup_exe_command() -> str:
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
    else:
        exe_path = Path(__file__).resolve().parent / "SeratoYouTube.exe"
    return f'"{exe_path}"'


def _mac_launch_agent_plist() -> str:
    # Inside a .app, sys.executable is Contents/MacOS/SeratoYouTube.
    exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(sys.executable)
    args = [str(exe)] if getattr(sys, "frozen", False) else [str(exe), str(Path(__file__).resolve())]
    from xml.sax.saxutils import escape
    items = "".join(f"<string>{escape(a)}</string>" for a in args + ["--tray"])
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>'
        "<key>Label</key><string>com.seratoyoutube.overlay</string>"
        f"<key>ProgramArguments</key><array>{items}</array>"
        "<key>RunAtLoad</key><true/>"
        "</dict></plist>\n"
    )


def is_startup_enabled() -> bool:
    if IS_MAC:
        return MAC_LAUNCH_AGENT.exists()
    if not IS_WIN:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, STARTUP_REG_NAME)
            return bool(val)
    except OSError:
        return False


def set_startup_enabled(enabled: bool = True) -> bool:
    if IS_MAC:
        try:
            if enabled:
                MAC_LAUNCH_AGENT.parent.mkdir(parents=True, exist_ok=True)
                MAC_LAUNCH_AGENT.write_text(_mac_launch_agent_plist())
            else:
                MAC_LAUNCH_AGENT.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    if not IS_WIN:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, STARTUP_REG_NAME, 0, winreg.REG_SZ, _startup_exe_command())
            else:
                try:
                    winreg.DeleteValue(key, STARTUP_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


class WinHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, callback, show_callback=None):
        super().__init__()
        self.callback = callback
        self.show_callback = show_callback or callback

    def nativeEventFilter(self, eventType, message):
        if eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self.callback()
                    return True, 0
                if WM_SHOW_OVERLAY and msg.message == WM_SHOW_OVERLAY:
                    self.show_callback()
                    return True, 0
            except Exception:
                pass
        return False, 0


# ---------------------------------------------------------------- workers

class SearchWorker(QThread):
    done = pyqtSignal(int, list)
    failed = pyqtSignal(int, str)

    def __init__(self, token: int, query: str, base_dir: Path):
        super().__init__()
        self.token, self.query, self.base_dir = token, query, base_dir

    def run(self):
        try:
            self.done.emit(self.token, search_youtube(self.query, max_results=12, base_dir=self.base_dir))
        except Exception as e:
            self.failed.emit(self.token, str(e))


class SuggestWorker(SearchWorker):
    """Same signals as SearchWorker, so results land in the same list."""

    def __init__(self, token: int, seed: Dict, base_dir: Path):
        super().__init__(token, "", base_dir)
        self.seed = seed

    def run(self):
        try:
            self.done.emit(self.token, suggest_next(self.seed, base_dir=self.base_dir))
        except Exception as e:
            self.failed.emit(self.token, str(e))


class DownloadWorker(QThread):
    progress = pyqtSignal(str, float)
    finished_ok = pyqtSignal(str, str)
    failed = pyqtSignal(str, str)

    def __init__(self, item: Dict, target_crate: str, audio_format: str, base_dir: Path):
        super().__init__()
        self.item = item
        self.vid = item.get("id") or item.get("title") or ""
        self.target_crate = target_crate
        self.audio_format = audio_format
        self.base_dir = base_dir

    def run(self):
        try:
            out = download_youtube_track(
                self.item,
                progress_callback=lambda pct, _m: self.progress.emit(self.vid, pct),
                target_crate=self.target_crate,
                audio_format=self.audio_format,
                base_dir=self.base_dir,
            )
            self.finished_ok.emit(self.vid, str(Path(out).resolve()))
        except Exception as e:
            self.failed.emit(self.vid, str(e))


# ---------------------------------------------------------------- widgets

class DraggableCratePill(QLabel):
    """
    A compact draggable badge that drags the currently selected Crate folder
    into Serato 4's Crate sidebar or VirtualDJ's folder list.
    """

    def __init__(self, folder_getter, parent=None):
        super().__init__("📁 Drag Crate ⣿", parent)
        self._folder_getter = folder_getter
        self._press: Optional[QPoint] = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Drag this badge into Serato's Crate sidebar (or VirtualDJ) to add/refresh the Crate folder")
        self.setStyleSheet(
            """
            QLabel {
                background: #1E222B;
                color: #34D399;
                border: 1px solid #059669;
                border-radius: 5px;
                padding: 3px 8px;
                font-size: 11px;
                font-weight: 700;
            }
            QLabel:hover { background: #06382C; }
            """
        )

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._press = e.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(e)

    def mouseMoveEvent(self, e):
        if not (e.buttons() & Qt.MouseButton.LeftButton) or self._press is None:
            return
        if (e.position().toPoint() - self._press).manhattanLength() < QApplication.startDragDistance():
            return
        self._press = None
        folder: Path = self._folder_getter()
        folder.mkdir(parents=True, exist_ok=True)

        drag = QDrag(self)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(folder.resolve()))])
        drag.setMimeData(mime)

        pix = QPixmap(220, 28)
        pix.fill(QColor("#0F1115"))
        p = QPainter(pix)
        p.setPen(QColor("#10B981"))
        p.drawRect(0, 0, 219, 27)
        p.setPen(QColor("#FFFFFF"))
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, f"📁 Crate: {folder.name}")
        p.end()
        drag.setPixmap(pix)
        drag.exec(Qt.DropAction.CopyAction)
        self.setCursor(Qt.CursorShape.OpenHandCursor)


class ResultRow(QWidget):
    """One dropdown row: title / artist • time, plus a state badge on the right when downloading or ready."""

    def __init__(self, data: Dict, width: int = WIDTH - 24):
        super().__init__()
        self.data = data
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 10, 4)
        lay.setSpacing(10)

        col = QVBoxLayout()
        col.setSpacing(0)
        self.title = QLabel()
        self.title.setStyleSheet("color:#F3F4F6; font-size:13px; font-weight:600; background:transparent;")
        self.sub = QLabel()
        self.sub.setStyleSheet("color:#8B90A0; font-size:11px; background:transparent;")
        col.addWidget(self.title)
        col.addWidget(self.sub)
        lay.addLayout(col, 1)

        self.badge = QLabel()
        self.badge.setFixedSize(62, 22)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.badge)

        text_w = width - 12 - 10 - 10 - 62
        fm_t = self.title.fontMetrics()
        self.title.setText(fm_t.elidedText(data.get("title") or "", Qt.TextElideMode.ElideRight, text_w))
        sub = " • ".join(
            x for x in (data.get("mix_hint") or "", data.get("artist") or "", format_duration(data.get("duration") or 0)) if x
        )
        self.sub.setText(self.sub.fontMetrics().elidedText(sub, Qt.TextElideMode.ElideRight, text_w))

        self.set_state("ready" if self.is_ready() else "idle")

    def is_ready(self) -> bool:
        fp = self.data.get("file_path") or ""
        return bool(self.data.get("downloaded") and fp and Path(fp).exists())

    def set_state(self, state: str, pct: float = 0.0):
        if state == "idle":
            self.badge.hide()
            return
        styles = {
            "loading": (f"{pct:.0f}%", "#FBBF24", "#B45309", "#2A2110"),
            "ready": ("DRAG ⣿", "#34D399", "#059669", "#06281F"),
            "error": ("RETRY", "#F87171", "#B91C1C", "#2A1212"),
        }
        text, fg, border, bg = styles[state]
        self.badge.setText(text)
        self.badge.setStyleSheet(
            f"QLabel{{color:{fg}; border:1px solid {border}; background:{bg};"
            f" border-radius:4px; font-size:10px; font-weight:700;}}"
        )
        self.badge.show()


class ResultsList(QListWidget):
    """Dropdown list. Instant download on mouse-down; drag a ready row = native file drop (CF_HDROP)."""

    row_pressed = pyqtSignal(QListWidgetItem)
    track_drag_completed = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._press: Optional[QPoint] = None
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def row_widget(self, item: QListWidgetItem) -> Optional[ResultRow]:
        w = self.itemWidget(item)
        return w if isinstance(w, ResultRow) else None

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._press = e.position().toPoint()
            item = self.itemAt(self._press)
            if item is not None:
                self.row_pressed.emit(item)
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if not (e.buttons() & Qt.MouseButton.LeftButton) or self._press is None:
            return
        if (e.position().toPoint() - self._press).manhattanLength() < QApplication.startDragDistance():
            return
        item = self.itemAt(self._press)
        row = self.row_widget(item) if item else None
        if not row or not row.is_ready():
            return
        self._press = None

        drag = QDrag(self)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(row.data["file_path"])])
        drag.setMimeData(mime)

        label = (row.data.get("title") or "")[:40]
        pix = QPixmap(280, 30)
        pix.fill(QColor("#0F1115"))
        p = QPainter(pix)
        p.setPen(QColor("#10B981"))
        p.drawRect(0, 0, 279, 29)
        p.setPen(QColor("#FFFFFF"))
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, f"🎵 {label}")
        p.end()
        drag.setPixmap(pix)
        drag.exec(Qt.DropAction.CopyAction)
        self.track_drag_completed.emit(row.data)


# ---------------------------------------------------------------- search + download behaviour

DJ_APPS = {
    "serato": ("Serato DJ Pro", "Serato DJ Lite"),
    "vdj": ("VirtualDJ",),
    "both": MAC_DJ_APPS,
}


class SearchMixin:
    """
    Search, "what to play next", click-to-download and drag-to-deck, shared by the
    compact bar and the full window's Search page. The host provides: search (QLineEdit),
    status (QLabel), next_btn, results (ResultsList), _rows, _downloads, _search_workers,
    _search_token, the settings getters and _set_results_height().
    """

    def row_width(self) -> int:
        return WIDTH - 24

    def dj_apps(self):
        return DJ_APPS.get(self.dj_target(), MAC_DJ_APPS)

    def on_track_drag_completed(self, data: Dict):
        """
        Called right when the user releases the mouse after dragging a song onto a deck.
        Clears the search box (leaving the results dropdown visible) and returns keyboard
        focus to Serato / VirtualDJ.
        """
        self._now_playing = data
        title = data.get("title") or "this track"
        self.next_btn.setToolTip(f"What to play after: {title}")
        if self.clear_search_on_drop():
            self.search.clear()
        if self.focus_dj_on_drop():
            QTimer.singleShot(60, lambda: focus_window_under_cursor(self.dj_apps()))
        # Like VirtualDJ's suggestions: the list becomes "what to play next".
        QTimer.singleShot(150, self.start_suggest)

    # ---- search
    def start_search(self):
        q = self.search.text().strip()
        if not q:
            self.clear_results()
            return
        self._search_token += 1
        self.status.setText("searching…")
        w = SearchWorker(self._search_token, q, self.base_dir())
        w.done.connect(self.on_results)
        w.failed.connect(self.on_search_failed)
        w.finished.connect(lambda w=w: self._search_workers.remove(w) if w in self._search_workers else None)
        self._search_workers.append(w)
        w.start()

    def start_suggest(self):
        seed = getattr(self, "_now_playing", None)
        if not seed:
            # Nothing dragged from the overlay yet: use the highlighted result.
            item = self.results.currentItem()
            row = self.results.row_widget(item) if item else None
            seed = row.data if row else None
        if not seed:
            self.status.setText("pick a track first")
            return
        self._search_token += 1
        self._suggest_token = self._search_token
        self._suggest_title = seed.get("title") or ""
        self.status.setText("finding next…")
        w = SuggestWorker(self._search_token, seed, self.base_dir())
        w.done.connect(self.on_results)
        w.failed.connect(self.on_search_failed)
        w.finished.connect(lambda w=w: self._search_workers.remove(w) if w in self._search_workers else None)
        self._search_workers.append(w)
        w.start()

    def on_results(self, token: int, items: List[Dict]):
        if token != self._search_token:
            return
        self.status.setText("" if items else "no results")
        if items and token == getattr(self, "_suggest_token", None):
            self.status.setText(f"next after: {self._suggest_title[:18]}")
        self.results.clear()
        self._rows.clear()
        for data in items:
            vid = data.get("id") or data.get("title") or ""
            row = ResultRow(data, self.row_width())
            if vid in self._downloads and self._downloads[vid].isRunning():
                row.set_state("loading")
            li = QListWidgetItem(self.results)
            li.setSizeHint(QSize(self.row_width(), ROW_H))
            self.results.setItemWidget(li, row)
            self._rows[vid] = row
        self._set_results_height()

    def on_search_failed(self, token: int, err: str):
        if token == self._search_token:
            self.status.setText("search failed")
            self.status.setToolTip(err)

    def clear_results(self):
        self.results.clear()
        self._rows.clear()
        self.status.setText("")
        self._set_results_height()

    # ---- download
    def on_item_clicked(self, item: QListWidgetItem):
        row = self.results.row_widget(item)
        if not row or row.is_ready():
            return
        vid = row.data.get("id") or row.data.get("title") or ""
        if vid in self._downloads and self._downloads[vid].isRunning():
            return
        row.set_state("loading", 0)
        w = DownloadWorker(
            row.data,
            target_crate=self.active_crate(),
            audio_format=self.audio_format(),
            base_dir=self.base_dir(),
        )
        w.progress.connect(self.on_dl_progress)
        w.finished_ok.connect(self.on_dl_done)
        w.failed.connect(self.on_dl_failed)
        self._downloads[vid] = w
        w.start()

    def on_dl_progress(self, vid: str, pct: float):
        row = self._rows.get(vid)
        if row:
            row.set_state("loading", pct)

    def on_dl_done(self, vid: str, path: str):
        row = self._rows.get(vid)
        if row:
            row.data["downloaded"] = True
            row.data["file_path"] = path
            row.set_state("ready")

    def on_dl_failed(self, vid: str, err: str):
        row = self._rows.get(vid)
        if row:
            row.set_state("error")
            row.setToolTip(err)
