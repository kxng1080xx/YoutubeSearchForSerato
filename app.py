"""
Serato 4 & VirtualDJ YouTube — a full window (Search, Mix → Crate, Crates, Settings,
see main_window.py) plus this compact always-on-top search bar. ⤢ / ⤡ switch between them.

- Type -> Enter -> results drop down
- Click any result -> downloads immediately in max quality (320 kbps M4A/MP3 or Lossless)
- Drag a green DRAG row onto a Serato or VirtualDJ deck -> clears search box (keeps results)
  and hands keyboard focus back to Serato / VirtualDJ
- Gear (⚙) button opens a compact Settings & Crates drawer to create/select Crates,
  drag a Crate folder into Serato/VirtualDJ, and configure format/startup options.
"""

from ui_common import *  # noqa: F401,F403  (helpers, workers and widgets shared with the full window)
from main_window import MainWindow
import yt_engine


# ---------------------------------------------------------------- overlay

class Overlay(SearchMixin, QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedWidth(WIDTH)
        self.app_icon = create_app_icon()
        self.setWindowIcon(self.app_icon)
        self.setWindowTitle("Serato YouTube")

        self.settings = QSettings("SeratoYouTube", "Overlay")
        yt_engine.COOKIES_BROWSER = str(self.settings.value("cookies_browser", "") or "")
        self._drag_offset: Optional[QPoint] = None
        self._search_token = 0
        self._search_workers: List[SearchWorker] = []
        self._downloads: Dict[str, DownloadWorker] = {}
        self._rows: Dict[str, ResultRow] = {}
        self._force_quit = False
        self._tray_hint_shown = False

        self._build_ui()
        self.full = MainWindow(self)
        self._setup_tray()
        self._register_hotkey()
        self._restore_position()

    # ---- settings getters
    def base_dir(self) -> Path:
        saved = self.settings.value("base_dir", "")
        if saved:
            return Path(str(saved))
        return YOUTUBE_DIR

    def active_crate(self) -> str:
        return str(self.settings.value("active_crate", "YouTube") or "YouTube")

    def mix_downloads(self) -> int:
        """How many Mix → Crate tracks download at once (Settings)."""
        try:
            return max(1, min(8, int(self.settings.value("mix_downloads", 3))))
        except (TypeError, ValueError):
            return 3

    def audio_format(self) -> str:
        return str(self.settings.value("audio_format", "m4a") or "m4a")

    def clear_search_on_drop(self) -> bool:
        val = self.settings.value("clear_search_on_drop", "true")
        return str(val).lower() not in ("false", "0", "no")

    def focus_dj_on_drop(self) -> bool:
        val = self.settings.value("focus_dj_on_drop", "true")
        return str(val).lower() not in ("false", "0", "no")

    def ui_mode(self) -> str:
        """full (the main window) or compact (this always-on-top bar)."""
        return "compact" if self.settings.value("ui_mode", "full") == "compact" else "full"

    def dj_target(self) -> str:
        """serato, vdj or both: which app mix crates are written for and refocused."""
        return str(self.settings.value("dj_target", "both") or "both")

    # ---- UI
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.card = QFrame()
        self.card.setObjectName("card")
        self.card.setStyleSheet(
            """
            #card { background: rgba(17,18,22,248); border: 1px solid #2A2D36; border-radius: 10px; }
            QLineEdit { background: transparent; border: none; color: #F9FAFB; font-size: 14px;
                        font-family: 'Segoe UI'; padding: 4px 2px; selection-background-color: #FF0033; }
            QLineEdit#subInput { background: #1B1E26; border: 1px solid #2E3340; border-radius: 5px;
                                 font-size: 12px; padding: 4px 8px; }
            QLineEdit#subInput:focus { border: 1px solid #FF0033; }
            QComboBox { background: #1B1E26; color: #F3F4F6; border: 1px solid #2E3340;
                        border-radius: 5px; padding: 4px 8px; font-size: 12px; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background: #181A20; color: #F3F4F6; selection-background-color: #FF0033; }
            QListWidget { background: transparent; border: none; border-top: 1px solid #23262E; outline: 0; }
            QListWidget::item { border-radius: 6px; margin: 1px 4px; }
            QListWidget::item:hover { background: #1E2129; }
            QListWidget::item:selected { background: #252935; }
            QPushButton#iconBtn { background: transparent; color: #8B90A0; border: none; font-size: 14px; border-radius: 4px; }
            QPushButton#iconBtn:hover { color: #FFFFFF; background: #232730; }
            QPushButton#close { background: transparent; color: #6B7080; border: none; font-size: 13px; }
            QPushButton#close:hover { color: #FF0033; }
            QPushButton#smallBtn { background: #252934; color: #E5E7EB; border: 1px solid #363B48;
                                   border-radius: 5px; padding: 4px 10px; font-size: 11px; font-weight: 600; }
            QPushButton#smallBtn:hover { background: #303543; border-color: #FF0033; }
            QCheckBox { color: #D1D5DB; font-size: 11px; spacing: 6px; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 2px; }
            QScrollBar::handle:vertical { background: #353946; border-radius: 3px; min-height: 20px; }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
            """
        )
        outer.addWidget(self.card)

        cl = QVBoxLayout(self.card)
        cl.setContentsMargins(6, 6, 6, 6)
        cl.setSpacing(4)

        # ---- Top Search Bar
        bar = QHBoxLayout()
        bar.setContentsMargins(6, 0, 2, 0)
        bar.setSpacing(6)

        self.grip = QLabel("▶")
        self.grip.setToolTip("Drag to move overlay")
        self.grip.setCursor(Qt.CursorShape.SizeAllCursor)
        self.grip.setStyleSheet("color:#FF0033; font-size:13px; background:transparent;")
        bar.addWidget(self.grip)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search YouTube…  (Enter)")
        self.search.returnPressed.connect(self.start_search)
        bar.addWidget(self.search, 1)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#8B90A0; font-size:11px; background:transparent;")
        bar.addWidget(self.status)

        self.next_btn = QPushButton("Next ▸")
        self.next_btn.setObjectName("smallBtn")
        self.next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_btn.setToolTip("What to play next: after the track you last dragged to a deck, or the highlighted result")
        self.next_btn.clicked.connect(self.start_suggest)
        bar.addWidget(self.next_btn)

        self.crate_tag = QPushButton()
        self.crate_tag.setObjectName("smallBtn")
        self.crate_tag.setCursor(Qt.CursorShape.PointingHandCursor)
        self.crate_tag.setToolTip("Active download Crate (click to open Settings & Crates)")
        self.crate_tag.clicked.connect(self.toggle_settings_drawer)
        bar.addWidget(self.crate_tag)

        expand_btn = QPushButton("⤢")
        expand_btn.setObjectName("iconBtn")
        expand_btn.setFixedSize(24, 24)
        expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        expand_btn.setToolTip("Open the full app (Mix → Crate, Crates, Settings)")
        expand_btn.clicked.connect(lambda: self.switch_mode("full"))
        bar.addWidget(expand_btn)

        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setObjectName("iconBtn")
        self.settings_btn.setFixedSize(24, 24)
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.setToolTip("Settings & Crates")
        self.settings_btn.clicked.connect(self.toggle_settings_drawer)
        bar.addWidget(self.settings_btn)

        min_btn = QPushButton("—")
        min_btn.setObjectName("iconBtn")
        min_btn.setFixedSize(22, 22)
        min_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        min_btn.setToolTip(f"Minimize to system tray ({HOTKEY_LABEL})")
        min_btn.clicked.connect(self.hide_to_tray)
        bar.addWidget(min_btn)

        close_btn = QPushButton("✕")
        close_btn.setObjectName("close")
        close_btn.setFixedSize(22, 22)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip("Quit Serato YouTube")
        close_btn.clicked.connect(self.quit_app)
        bar.addWidget(close_btn)

        cl.addLayout(bar)

        # ---- Collapsible Settings & Crates Drawer
        self.settings_drawer = QFrame()
        self.settings_drawer.setStyleSheet(
            "QFrame#drawer { border-top: 1px solid #252830; padding-top: 4px; background: transparent; }"
        )
        self.settings_drawer.setObjectName("drawer")
        dl = QVBoxLayout(self.settings_drawer)
        dl.setContentsMargins(8, 6, 8, 6)
        dl.setSpacing(7)

        # Row 1: Active Crate selector + Drag Crate pill
        r_crate = QHBoxLayout()
        r_crate.setSpacing(6)
        lbl_c = QLabel("Crate:")
        lbl_c.setFixedWidth(52)
        lbl_c.setStyleSheet("color:#9CA3AF; font-size:11px; font-weight:600;")
        r_crate.addWidget(lbl_c)

        self.crate_combo = QComboBox()
        self.crate_combo.currentTextChanged.connect(self.on_crate_selected)
        r_crate.addWidget(self.crate_combo, 1)

        self.drag_crate_pill = DraggableCratePill(
            lambda: get_crate_folder(self.active_crate(), self.base_dir())
        )
        r_crate.addWidget(self.drag_crate_pill)
        dl.addLayout(r_crate)

        # Row 2: Create New Crate
        r_new_crate = QHBoxLayout()
        r_new_crate.setSpacing(6)
        lbl_nc = QLabel("New:")
        lbl_nc.setFixedWidth(52)
        lbl_nc.setStyleSheet("color:#9CA3AF; font-size:11px; font-weight:600;")
        r_new_crate.addWidget(lbl_nc)

        self.new_crate_input = QLineEdit()
        self.new_crate_input.setObjectName("subInput")
        self.new_crate_input.setPlaceholderText("New crate name (e.g. Dancehall, Afrobeats)…")
        self.new_crate_input.returnPressed.connect(self.on_create_crate)
        r_new_crate.addWidget(self.new_crate_input, 1)

        btn_create = QPushButton("+ Create Crate")
        btn_create.setObjectName("smallBtn")
        btn_create.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_create.clicked.connect(self.on_create_crate)
        r_new_crate.addWidget(btn_create)
        dl.addLayout(r_new_crate)

        # Row 3: Audio Quality / Format
        r_fmt = QHBoxLayout()
        r_fmt.setSpacing(6)
        lbl_fmt = QLabel("Quality:")
        lbl_fmt.setFixedWidth(52)
        lbl_fmt.setStyleSheet("color:#9CA3AF; font-size:11px; font-weight:600;")
        r_fmt.addWidget(lbl_fmt)

        self.format_combo = QComboBox()
        self.format_combo.addItem("M4A — 320 kbps AAC (Best for Serato & VDJ)", "m4a")
        self.format_combo.addItem("MP3 — 320 kbps CBR", "mp3")
        self.format_combo.addItem("FLAC — Lossless Compressed", "flac")
        self.format_combo.addItem("WAV — Lossless Uncompressed", "wav")
        saved_fmt = self.audio_format()
        idx_fmt = self.format_combo.findData(saved_fmt)
        if idx_fmt >= 0:
            self.format_combo.setCurrentIndex(idx_fmt)
        self.format_combo.currentIndexChanged.connect(self.on_format_changed)
        r_fmt.addWidget(self.format_combo, 1)
        dl.addLayout(r_fmt)

        # Row 4: Folder Path
        r_dir = QHBoxLayout()
        r_dir.setSpacing(6)
        lbl_dir = QLabel("Folder:")
        lbl_dir.setFixedWidth(52)
        lbl_dir.setStyleSheet("color:#9CA3AF; font-size:11px; font-weight:600;")
        r_dir.addWidget(lbl_dir)

        self.dir_label = QLineEdit(str(self.base_dir()))
        self.dir_label.setObjectName("subInput")
        self.dir_label.setReadOnly(True)
        r_dir.addWidget(self.dir_label, 1)

        btn_browse = QPushButton("Browse…")
        btn_browse.setObjectName("smallBtn")
        btn_browse.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_browse.clicked.connect(self.on_browse_folder)
        r_dir.addWidget(btn_browse)

        btn_open = QPushButton("Open")
        btn_open.setObjectName("smallBtn")
        btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_open.clicked.connect(
            lambda: open_folder(get_crate_folder(self.active_crate(), self.base_dir()))
        )
        r_dir.addWidget(btn_open)
        dl.addLayout(r_dir)

        # Row 5: Behavior Checkboxes
        r_opts = QHBoxLayout()
        r_opts.setSpacing(10)

        self.chk_clear_search = QCheckBox("Clear search box on drop")
        self.chk_clear_search.setChecked(self.clear_search_on_drop())
        self.chk_clear_search.toggled.connect(lambda v: self.settings.setValue("clear_search_on_drop", v))
        r_opts.addWidget(self.chk_clear_search)

        self.chk_focus_dj = QCheckBox("Return focus to DJ app")
        self.chk_focus_dj.setChecked(self.focus_dj_on_drop())
        self.chk_focus_dj.toggled.connect(lambda v: self.settings.setValue("focus_dj_on_drop", v))
        r_opts.addWidget(self.chk_focus_dj)

        self.chk_startup = QCheckBox("Run at Startup")
        self.chk_startup.setChecked(is_startup_enabled())
        self.chk_startup.toggled.connect(self.on_startup_toggled)
        r_opts.addWidget(self.chk_startup)
        r_opts.addStretch(1)
        dl.addLayout(r_opts)

        self.settings_drawer.hide()
        cl.addWidget(self.settings_drawer)

        # ---- Results List
        self.results = ResultsList()
        self.results.row_pressed.connect(self.on_item_clicked)
        self.results.itemClicked.connect(self.on_item_clicked)
        self.results.track_drag_completed.connect(self.on_track_drag_completed)
        self.results.hide()
        cl.addWidget(self.results)

        self._refresh_crates_combo()
        self._sync_window_height()

    def _sync_window_height(self):
        self.card.layout().activate()
        self.layout().activate()
        h = self.card.layout().sizeHint().height()
        self.setFixedHeight(max(42, h))

    def _refresh_crates_combo(self):
        crates = list_crates(self.base_dir())
        current = self.active_crate()
        if current not in crates:
            crates.append(current)
        self.crate_combo.blockSignals(True)
        self.crate_combo.clear()
        self.crate_combo.addItems(crates)
        self.crate_combo.setCurrentText(current)
        self.crate_combo.blockSignals(False)
        self.crate_tag.setText(f"📁 {current}")

    def refresh_crates(self):
        """Crates changed (new mix crate, new folder): update both windows."""
        self._refresh_crates_combo()
        if self.full.crates_page.isVisible():
            self.full.crates_page.refresh()

    def set_active_crate(self, name: str):
        self.settings.setValue("active_crate", name)
        self._refresh_crates_combo()

    def _sync_drawer_from_settings(self):
        """The full window's Settings page may have changed these."""
        for w, value in ((self.format_combo, self.audio_format()),):
            w.blockSignals(True)
            w.setCurrentIndex(max(0, w.findData(value)))
            w.blockSignals(False)
        self.dir_label.setText(str(self.base_dir()))
        for chk, value in ((self.chk_clear_search, self.clear_search_on_drop()),
                           (self.chk_focus_dj, self.focus_dj_on_drop()),
                           (self.chk_startup, is_startup_enabled())):
            chk.blockSignals(True)
            chk.setChecked(value)
            chk.blockSignals(False)

    def toggle_settings_drawer(self):
        if self.settings_drawer.isVisible():
            self.settings_drawer.hide()
            if self.status.text().startswith("created "):
                self.status.setText("")
        else:
            self._refresh_crates_combo()
            self._sync_drawer_from_settings()
            self.settings_drawer.show()
        self._sync_window_height()

    def on_crate_selected(self, name: str):
        if not name:
            return
        self.settings.setValue("active_crate", name)
        self.crate_tag.setText(f"📁 {name}")
        create_crate(name, self.base_dir())

    def on_create_crate(self):
        raw = self.new_crate_input.text().strip()
        if not raw:
            return
        folder = create_crate(raw, self.base_dir())
        clean_name = folder.name if folder.resolve() != self.base_dir().resolve() else "YouTube"
        self.settings.setValue("active_crate", clean_name)
        self.new_crate_input.clear()
        self._refresh_crates_combo()
        self.status.setText(f"created '{clean_name}'")
        QTimer.singleShot(
            2500,
            lambda: self.status.setText("") if self.status.text().startswith("created ") else None,
        )

    def on_format_changed(self, _idx: int):
        fmt = self.format_combo.currentData()
        if fmt:
            self.settings.setValue("audio_format", fmt)

    def on_browse_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, "Select YouTube Download Folder", str(self.base_dir()))
        if chosen:
            p = Path(chosen)
            self.settings.setValue("base_dir", str(p))
            self.dir_label.setText(str(p))
            self._refresh_crates_combo()

    def on_startup_toggled(self, checked: bool):
        set_startup_enabled(checked)
        if hasattr(self, "a_startup"):
            self.a_startup.blockSignals(True)
            self.a_startup.setChecked(checked)
            self.a_startup.blockSignals(False)

    def _set_results_height(self):
        n = self.results.count()
        if n == 0:
            self.results.hide()
        else:
            self.results.setFixedHeight(min(n, MAX_ROWS) * (ROW_H + 2) + 6)
            self.results.show()
        self._sync_window_height()

    # ---- window behaviour
    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            if self.settings_drawer.isVisible():
                self.settings_drawer.hide()
                self._sync_window_height()
            elif self.results.isVisible():
                self.search.clear()
                self.clear_results()
            else:
                self.hide_to_tray()
            return
        super().keyPressEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag_offset is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, e):
        if self._drag_offset is not None:
            self._drag_offset = None
            self.settings.setValue("pos", self.pos())

    def _restore_position(self):
        pos = self.settings.value("pos")
        screen = QApplication.primaryScreen().availableGeometry()
        if isinstance(pos, QPoint) and screen.adjusted(-50, -50, 50, 50).contains(pos):
            self.move(pos)
        else:
            self.move(screen.center().x() - WIDTH // 2, screen.top() + 60)

    def show_and_focus(self):
        self.show()
        self.raise_()
        self.activateWindow()
        self.search.setFocus()
        self.search.selectAll()

    def switch_mode(self, mode: str):
        self.settings.setValue("ui_mode", mode)
        if mode == "full":
            self.hide()
            self.full.show_and_focus()
        else:
            self.full.hide()
            self._refresh_crates_combo()
            self.show_and_focus()

    def current_window(self):
        return self.full if self.ui_mode() == "full" else self

    def show_current(self):
        self.current_window().show_and_focus()

    def toggle(self):
        w = self.current_window()
        if w.isVisible():
            self.hide_to_tray() if w is self else w.hide()
        else:
            self.show_current()

    def hide_to_tray(self):
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.tray.showMessage(
                "Serato YouTube is in the tray",
                f"Press {HOTKEY_LABEL} or click the tray icon to bring the search bar back." if IS_WIN else "Click the menu-bar icon to bring the search bar back.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )

    def closeEvent(self, e):
        if not self._force_quit:
            e.ignore()
            self.hide_to_tray()
        else:
            super().closeEvent(e)

    # ---- tray + hotkey
    def _setup_tray(self):
        self.tray = QSystemTrayIcon(self.app_icon, self)
        self.tray.setToolTip(f"Serato YouTube ({HOTKEY_LABEL})")
        menu = QMenu()
        a_toggle = QAction(f"Show / Hide  ({HOTKEY_LABEL})" if IS_WIN else "Show / Hide", self)
        a_toggle.triggered.connect(self.toggle)
        a_full = QAction("Full app", self)
        a_full.triggered.connect(lambda: self.switch_mode("full"))
        a_compact = QAction("Compact bar", self)
        a_compact.triggered.connect(lambda: self.switch_mode("compact"))
        a_mix = QAction("Mix → Crate…", self)
        a_mix.triggered.connect(lambda: (self.switch_mode("full"), self.full.show_page("Mix → Crate")))
        a_settings = QAction("Settings & Crates…", self)
        a_settings.triggered.connect(self._open_settings_from_tray)
        a_folder = QAction("Open YouTube folder", self)
        a_folder.triggered.connect(
            lambda: open_folder(get_crate_folder(self.active_crate(), self.base_dir()))
        )

        self.a_startup = QAction(STARTUP_LABEL, self)
        self.a_startup.setCheckable(True)
        self.a_startup.setChecked(is_startup_enabled())
        self.a_startup.toggled.connect(self._on_tray_startup_toggled)

        a_quit = QAction("Quit", self)
        a_quit.triggered.connect(self.quit_app)
        menu.addAction(a_toggle)
        menu.addAction(a_full)
        menu.addAction(a_compact)
        menu.addAction(a_mix)
        menu.addAction(a_settings)
        menu.addAction(a_folder)
        menu.addAction(self.a_startup)
        menu.addSeparator()
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self.toggle()
            if r in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
            else None
        )
        self.tray.show()

    def _open_settings_from_tray(self):
        if self.ui_mode() == "full":
            self.full.show_and_focus()
            self.full.show_page("Settings")
            return
        if not self.isVisible():
            self.show()
            self.raise_()
            self.activateWindow()
        if not self.settings_drawer.isVisible():
            self.toggle_settings_drawer()

    def _on_tray_startup_toggled(self, checked: bool):
        set_startup_enabled(checked)
        self.chk_startup.blockSignals(True)
        self.chk_startup.setChecked(checked)
        self.chk_startup.blockSignals(False)

    def _register_hotkey(self):
        if not IS_WIN:
            # ponytail: no global hotkey on macOS (needs Accessibility); menu-bar icon instead
            self.hotkey_ok = False
            return
        self._hotkey_filter = WinHotkeyFilter(self.toggle, self.show_current)
        QApplication.instance().installNativeEventFilter(self._hotkey_filter)
        self.hotkey_ok = bool(
            ctypes.windll.user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_Y)
        )

    def quit_app(self):
        self._force_quit = True
        self.settings.setValue("pos", self.pos())
        self.settings.setValue("full_geometry", self.full.saveGeometry())
        self.settings.sync()
        try:
            if IS_WIN:
                ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
        except Exception:
            pass
        self.tray.hide()
        QApplication.quit()


if IS_WIN:
    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.wintypes.DWORD),
            ("cntUsage", ctypes.wintypes.DWORD),
            ("th32ProcessID", ctypes.wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.wintypes.DWORD),
            ("cntThreads", ctypes.wintypes.DWORD),
            ("th32ParentProcessID", ctypes.wintypes.DWORD),
            ("pcPriClassBase", ctypes.wintypes.LONG),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]


def kill_other_instances() -> int:
    """
    Terminate any pre-existing SeratoYouTube.exe processes (excluding our own
    PID and our PyInstaller --onefile parent bootloader PID) so a stuck or
    hidden background process can never block the app from launching.
    """
    if not IS_WIN:
        return 0  # a macOS .app is kept single-instance by LaunchServices
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000

    my_pid = os.getpid()
    my_ppid = os.getppid()
    protected = {my_pid, my_ppid}

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.wintypes.HANDLE(-1).value or not snap:
        return 0

    killed_handles = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        has_proc = k32.Process32FirstW(snap, ctypes.byref(pe))
        while has_proc:
            exe_name = pe.szExeFile.lower()
            pid = int(pe.th32ProcessID)
            if exe_name == "seratoyoutube.exe" and pid not in protected:
                h_proc = k32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
                if h_proc:
                    k32.TerminateProcess(h_proc, 0)
                    killed_handles.append(h_proc)
            has_proc = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)

    for h_proc in killed_handles:
        k32.WaitForSingleObject(h_proc, 2000)
        k32.CloseHandle(h_proc)

    if killed_handles:
        import time
        time.sleep(0.2)

    return len(killed_handles)


def _sync_desktop_copy():
    """If the user has a direct copy of SeratoYouTube.exe on their Desktop, keep it updated."""
    try:
        if not getattr(sys, "frozen", False):
            return
        me = Path(sys.executable).resolve()
        for desk in (
            Path.home() / "OneDrive" / "Desktop" / "SeratoYouTube.exe",
            Path.home() / "Desktop" / "SeratoYouTube.exe",
        ):
            if desk.exists() and desk.resolve() != me:
                if abs(desk.stat().st_mtime - me.stat().st_mtime) > 2:
                    import shutil
                    shutil.copy2(me, desk)
    except Exception:
        pass


def already_running() -> bool:
    """
    Single-instance guard (named Win32 mutex).
    Uses ctypes.WinDLL(..., use_last_error=True) and retains the handle in
    module-level _MUTEX_HANDLE so Windows keeps the mutex alive for the life
    of the process.
    """
    global _MUTEX_HANDLE
    if not IS_WIN:
        return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.CreateMutexW.restype = ctypes.wintypes.HANDLE

    ctypes.set_last_error(0)
    _MUTEX_HANDLE = k32.CreateMutexW(None, False, "Local\\SeratoYouTubeOverlay")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if WM_SHOW_OVERLAY:
            ctypes.windll.user32.PostMessageW(HWND_BROADCAST, WM_SHOW_OVERLAY, 0, 0)
        return True
    return False


def _background_startup_tasks():
    _sync_desktop_copy()
    try:
        seed_existing_music_tracks()
    except Exception:
        pass


def main():
    start_hidden = "--tray" in sys.argv or "--minimized" in sys.argv
    if not start_hidden:
        # Always clear out any stuck/hidden background instance so launching
        # SeratoYouTube.exe guarantees the window opens and only 1 instance runs.
        kill_other_instances()

    if already_running():
        return

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    win = Overlay()
    if not start_hidden:
        win.show_current()
    if IS_MAC:
        # Clicking the Dock icon while hidden in the menu bar brings it back.
        app.applicationStateChanged.connect(
            lambda st: win.show_current()
            if st == Qt.ApplicationState.ApplicationActive and not win.isVisible() and not win.full.isVisible()
            else None
        )

    import threading
    threading.Thread(target=_background_startup_tasks, daemon=True).start()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
