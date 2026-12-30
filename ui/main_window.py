"""
Main window — QMainWindow shell with layout, splitters, and panel wiring.
"""

import os
import shutil
import time
from datetime import datetime, timedelta

import vlc

import qtawesome as qta
from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QHBoxLayout, QInputDialog, QLabel, QMainWindow,
    QMenu, QMessageBox, QProgressBar, QProgressDialog, QPushButton,
    QSplitter, QStatusBar, QVBoxLayout, QWidget,
)

from ui.theme import COLORS, DARK_THEME
from ui.search_bar import SearchFilterBar
from ui.debug_panel import DebugPanel
from ui.eq_dialog import EqualizerDialog, apply_eq_for_track
from ui.misc_dialogs import AuditLogDialog, RandomQueueDialog
from ui.play_log_panel import PlayLogPanel
from ui.preview_dialog import PreviewDock
from ui.queue_panel import QueuePanel
from ui.settings_dialog import SettingsDialog
from ui.sidebar import SidebarWidget
from ui.tag_bar import TagBar
from ui.toast_banner import ToastBanner
from ui.track_table import ALL_COLUMNS, DEFAULT_VISIBLE_COLUMNS, TrackTableModel, TrackTableView, _sort_value
from ui.transport_bar import TransportBar, VolumePanel, VolumeStrip

from core.audio_devices import list_audio_devices
from core.audio_router import make_router
from core.output_manager import OutputManager
from core.perf import perf
from core.waveform import WaveformWorker, deserialise_waveform, serialise_waveform
from ui.device_debug_dialog import AudioDeviceDebugDialog
from ui.waveform_bar import WaveformScrubBar
from ui.waveform_legend import WaveformLegend
from ui.waveform_settings_panel import WaveformSettingsPanel


class _GenreRenameWorker(QThread):
    """Background worker that renames a genre in the DB and file metadata."""

    progress = Signal(int, int)       # (current, total)
    error = Signal(str)               # per-file error message
    finished_ok = Signal(int)         # count of files updated

    def __init__(self, tracks, new_genre, db, parent=None):
        super().__init__(parent)
        self._tracks = tracks          # list of (rel_path, abs_path)
        self._new_genre = new_genre
        self._db = db

    def run(self):
        try:
            from mutagen import File as MutagenFile
        except Exception:
            MutagenFile = None

        total = len(self._tracks)
        updated = 0
        for i, (rel_path, abs_path) in enumerate(self._tracks):
            # Update database
            try:
                self._db.update_track_field(rel_path, 'genre', self._new_genre)
            except Exception as e:
                self.error.emit(f'DB error for {rel_path}: {e}')

            # Update file metadata
            if MutagenFile is not None and abs_path:
                try:
                    tags = MutagenFile(abs_path, easy=True)
                    if tags is not None:
                        tags['genre'] = self._new_genre
                        tags.save()
                        updated += 1
                except Exception as e:
                    self.error.emit(f'Metadata error for {abs_path}: {e}')

            self.progress.emit(i + 1, total)

        self.finished_ok.emit(updated)


class _MissingFileScanWorker(QThread):
    """Background worker that checks every track path for existence on disk."""

    progress = Signal(int, int)          # (current, total)
    missing_found = Signal(str, str)     # (rel_path, abs_path)
    finished_ok = Signal(int, int)       # (total_scanned, missing_count)

    def __init__(self, tracks, parent=None):
        super().__init__(parent)
        self._tracks = tracks            # list of (rel_path, abs_path)

    def run(self):
        total = len(self._tracks)
        missing = 0
        for i, (rel_path, abs_path) in enumerate(self._tracks):
            if not os.path.isfile(abs_path):
                missing += 1
                self.missing_found.emit(rel_path, abs_path)
            self.progress.emit(i + 1, total)
        self.finished_ok.emit(total, missing)


class _LibraryWalkWorker(QThread):
    """Background worker that walks the library root for audio files
    whose stored path isn't in the DB yet."""

    found = Signal(list)                 # list of new absolute paths

    def __init__(self, root, known, exts, rel_fn, parent=None):
        super().__init__(parent)
        self._root = root
        self._known = known              # snapshot set of stored paths
        self._exts = exts
        self._rel_fn = rel_fn

    def run(self):
        new = []
        for dirpath, _, filenames in os.walk(self._root):
            for name in filenames:
                if name.lower().endswith(self._exts):
                    ap = os.path.join(dirpath, name)
                    if self._rel_fn(ap) not in self._known:
                        new.append(ap)
        self.found.emit(new)


class MainWindow(QMainWindow):
    """Top-level window for the music player."""

    def __init__(self, db, config, parent=None, splash=None):
        super().__init__(parent)
        self.db = db
        self.config = config
        self._splash = splash

        self.setWindowTitle('Python Music Player')
        self.resize(1920, 1080)
        self.setMinimumSize(900, 500)
        self.setStyleSheet(DARK_THEME)

        # ── Data ─────────────────────────────────────────
        self.playlist = []
        self.genres = set()
        self.all_voters = set()
        self._path_set = set()
        self._path_to_idx = {}
        self.current_index = None
        self.is_playing = False
        self.is_paused = False
        self._last_action = 'stopped'
        self._play_started_at = 0.0
        self._consecutive_skips = 0
        self._show_hidden_tracks = False

        # Play queue: list of playlist indices
        self._play_queue = []
        self._selected_indices = []
        self._lite_mode = False

        # Playback speed
        self._speed = 1.0
        self._auto_reset_speed = True

        # Volume / mute
        self._muted = False
        self._pre_mute_vol = 100

        # Preview
        self._preview_dialog = None

        # Waveform worker
        self._waveform_worker = None
        self._wf_user_scrubbing = False

        # ── VLC ──────────────────────────────────────────
        # Instantiated eagerly: by the time the window appears the app
        # must be fully play-ready, with no first-play hitch.
        #
        # Single instance — audio routing is handled OUT-OF-BAND by
        # AudioRouter (which on Linux uses ``pactl move-sink-input``
        # because libvlc 3's audio_output_device_set is silently
        # broken on the pulse/pipewire-pulse backend).  See
        # ``core/audio_router.py`` for the full story.
        self.vlc_instance = vlc.Instance()
        self.vlc_player = self.vlc_instance.media_list_player_new()
        self.vlc_media_list = self.vlc_instance.media_list_new()
        # Cache the underlying media-player wrapper.  python-vlc returns
        # a NEW Python wrapper object each time you call
        # ``media_list_player.get_media_player()`` even though it points
        # to the same underlying libvlc object.  We need a stable
        # identity for AudioRouter (which keys per-player state by
        # ``id(player)``) and for event-manager hooks.
        self._main_mp = self.vlc_player.get_media_player()

        # ── Build the UI ─────────────────────────────────
        self._build_ui()

        # ── OutputManager: bedrock for audio device routing ──
        # Created after _build_ui so that _debug_log (which writes to the
        # debug panel) is available.  Built before the menu bar so the
        # Audio sub-menus can populate from manager state.
        self._output_mgr = OutputManager(
            self.vlc_instance, debug_log_fn=self._debug_log, parent=self,
        )
        self._output_mgr.scan(reason='startup')
        self._output_mgr.devices_changed.connect(self._refresh_audio_device_menus)
        self._output_mgr.device_disappeared.connect(self._on_device_disappeared)
        self._output_mgr.device_appeared.connect(self._on_device_appeared)
        # Start hot-plug polling slightly after startup so it doesn't
        # contend with first-paint work.
        QTimer.singleShot(2000,
                          lambda: self._output_mgr.start_periodic_scan(3000))

        # ── AudioRouter: actually pins streams to their target sinks ──
        # Sits next to OutputManager (which decides WHICH device to
        # talk to) and handles the HOW.  See core/audio_router.py for
        # the per-OS strategy.  Beep-test (OutputManager) and preview
        # (PreviewDock) also share this single router instance.
        self._router = make_router(debug_log_fn=self._debug_log,
                                   parent=self)
        self._debug_log('INFO', f'AudioRouter backend: {self._router.name()}')
        self._output_mgr.set_router(self._router)
        self._router.attach(self._vlc_mp(), label='main')
        # Pre-pin the configured device on the persistent player so
        # backends that honour audio_output_device_set only on the
        # *next* play (Windows mmdevice) have it in place before the
        # user's first click on play.  On pulse this is a near no-op
        # (no sink-input exists yet so it just records the desired
        # sink for the next pin call).
        try:
            self._router.pin_player(self._vlc_mp(), self._active_sink_id())
        except Exception as e:
            self._debug_log(
                'WARN',
                f'Initial pre-pin failed (harmless, will retry on first play): {e}')
        # Re-pin every time playback starts (handles new tracks creating
        # new sink-inputs, which can happen if libvlc tears down/re-creates
        # its pulse stream between media items).
        try:
            em = self._vlc_mp().event_manager()
            em.event_attach(
                vlc.EventType.MediaPlayerPlaying,
                lambda evt: self._router.pin_player(
                    self._vlc_mp(), self._active_sink_id()),
            )
        except Exception as e:
            self._debug_log(
                'ERROR',
                f'Failed to attach MediaPlayerPlaying event for routing: {e}')

        self._device_debug_dialog = None  # lazily created

        # Waveform-scrub visibility is intentionally not persisted —
        # every session starts with the normal scrub bar regardless of
        # the previous session.  Force False before _build_menu_bar so
        # the View → Waveform check state matches.
        self.config.waveform_enabled = False

        self._build_menu_bar()
        self._build_status_bar()

        # ── Poll timer (replaces Tk's self.after(500, ...)) ──
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()

        # ── Keyboard shortcuts ───────────────────────────
        self._bind_shortcuts()

        # ── Apply configured main audio output device ────
        self._apply_main_audio_device()

        # ── Accept drag-and-drop from file manager ───────
        self.setAcceptDrops(True)

        # ── Defer heavy data loading so the window paints first ──
        if self._splash:
            self._load_tracks()          # load synchronously behind splash
            self._splash = None          # release reference
        else:
            QTimer.singleShot(0, self._load_tracks)

    def _build_ui(self):
        """Construct the main layout with splitters."""
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ── Main horizontal splitter: [sidebar | center | right panel] ──
        self._main_splitter = QSplitter(Qt.Horizontal)
        main_layout.addWidget(self._main_splitter)

        # Left sidebar: genre list + playlists
        self._sidebar = SidebarWidget()
        self._connect_sidebar()

        # Center: now-playing + transport + track table
        self._center = QWidget()
        center_layout = QVBoxLayout(self._center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)

        # Now-playing bar
        now_playing_bar = QWidget()
        now_playing_bar.setStyleSheet(f'background-color: {COLORS["bg_dark"]};')
        np_layout = QHBoxLayout(now_playing_bar)
        np_layout.setContentsMargins(8, 4, 8, 4)
        self._lbl_genre = QLabel('')
        self._lbl_genre.setStyleSheet(
            f'color: {COLORS["cyan"]}; font-size: 15px; font-weight: bold; padding: 2px 6px;')
        np_layout.addWidget(self._lbl_genre)
        self._lbl_now_playing = QLabel('Not Playing')
        self._lbl_now_playing.setStyleSheet('font-size: 18px; font-weight: bold;')
        np_layout.addWidget(self._lbl_now_playing)
        np_layout.addStretch()

        center_layout.addWidget(now_playing_bar)

        # Full-width waveform scrub bar (sits above transport controls)
        self._waveform_bar = WaveformScrubBar(self)
        self._waveform_bar.scrub_pressed.connect(self._on_wf_scrub_pressed)
        self._waveform_bar.scrub_moved.connect(self._on_wf_scrub_moved)
        self._waveform_bar.scrub_released.connect(self._on_wf_scrub_released)
        self._waveform_bar.setStyleSheet(f'background-color: {COLORS["bg_dark"]};')
        center_layout.addWidget(self._waveform_bar)

        # Frequency colour legend (sits below waveform bar)
        self._waveform_legend = WaveformLegend(self)
        self._waveform_legend.setStyleSheet(f'background-color: {COLORS["bg_dark"]};')
        center_layout.addWidget(self._waveform_legend)

        # Waveform settings panel (collapsible, hidden by default)
        self._waveform_settings_panel = WaveformSettingsPanel(self)
        self._waveform_settings_panel.visual_changed.connect(self._on_wf_visual_changed)
        self._waveform_settings_panel.analysis_changed.connect(self._on_wf_analysis_changed)
        self._waveform_settings_panel.height_changed.connect(self._waveform_bar.apply_height)
        self._waveform_settings_panel.hide()
        center_layout.addWidget(self._waveform_settings_panel)

        # Transport bar (buttons + time labels; plain slider fallback only)
        self._transport = TransportBar(self)
        self._transport.setStyleSheet(f'background-color: {COLORS["bg_dark"]};')
        # Always start with the plain (thick) TickSlider in the transport
        # row — TransportBar's default is a WaveformScrubBar which, with
        # no data loaded, paints as a thin midpoint line and looks like
        # a half-broken progress bar.  The standalone waveform widget
        # above is what the View menu toggles.  config.waveform_enabled
        # is already forced False earlier in __init__.
        self._transport.swap_scrub_mode(False)
        self._waveform_bar.hide()
        self._waveform_legend.hide()
        self._connect_transport()

        # Jump-to-playing button (next to stop in transport row)
        self.btn_jump = QPushButton()
        self.btn_jump.setIcon(qta.icon('mdi6.crosshairs-gps', color=COLORS['fg']))
        self.btn_jump.setFixedSize(34, 28)
        self.btn_jump.setIconSize(self.btn_jump.size() * 0.55)
        self.btn_jump.setToolTip('Jump to now playing track')
        self.btn_jump.setStyleSheet('min-height: 0px; padding: 0px;')
        self.btn_jump.clicked.connect(self._jump_to_playing)
        self._transport._row1.insertWidget(2, self.btn_jump)  # after stop

        # EQ button (next to speed controls in transport row)
        self._btn_eq = QPushButton()
        self._icon_eq_off = qta.icon('mdi6.equalizer', color=COLORS['fg'])
        self._icon_eq_on = qta.icon('mdi6.equalizer', color=COLORS['green_text'])
        self._btn_eq.setIcon(self._icon_eq_off)
        self._btn_eq.setFixedSize(34, 28)
        self._btn_eq.setIconSize(self._btn_eq.size() * 0.55)
        self._btn_eq.setToolTip('Equalizer')
        self._btn_eq.setStyleSheet('min-height: 0px; padding: 0px;')
        self._btn_eq.clicked.connect(self._show_eq_dialog)
        # Insert after auto-reset checkbox (end of speed section)
        self._transport._row1.addWidget(self._btn_eq)

        center_layout.addWidget(self._transport)

        # Search row (full width, own line)
        self._search_bar = SearchFilterBar(self)
        self._search_widget = self._search_bar.create_search_widget(self)
        self._connect_search_bar()
        center_layout.addWidget(self._search_widget)

        # Tags (left) + filter combos (right) on same row
        tag_filter_row = QWidget()
        tag_filter_layout = QHBoxLayout(tag_filter_row)
        tag_filter_layout.setContentsMargins(8, 0, 8, 0)
        tag_filter_layout.setSpacing(8)
        self._tag_bar = TagBar(self)
        self._tag_bar.tags_changed.connect(self._on_tags_changed)
        tag_filter_layout.addWidget(self._tag_bar)

        btn_col_reset = QPushButton()
        btn_col_reset.setIcon(qta.icon('mdi6.table-column-width', color=COLORS['fg_dim']))
        btn_col_reset.setFixedSize(26, 22)
        btn_col_reset.setIconSize(btn_col_reset.size() * 0.65)
        btn_col_reset.setToolTip('Reset column widths')
        btn_col_reset.setStyleSheet('border: none;')
        btn_col_reset.clicked.connect(self._reset_column_widths)
        tag_filter_layout.addWidget(btn_col_reset)

        tag_filter_layout.addStretch()
        tag_filter_layout.addWidget(self._search_bar)
        center_layout.addWidget(tag_filter_row)

        # Track table
        self._track_model = TrackTableModel(self)
        self._track_table = TrackTableView(self)
        self._track_table.setModel(self._track_model)

        # Filter + sort state (applied in _apply_filters)
        self._filter_state = {
            'genre': None,          # set of genres, or None for All
            'tags': set(),
            'search_tokens': [],    # [(field_fn_or_None, term), ...]
            'rating': None,         # (op, val) or None
            'liked_by': None,       # voter name or None
            'first_played': 'All',
            'last_played': 'All',
            'file_created': 'All',
            'date_added': 'All',
            'length_label': 'All',
            'length_range': (None, None),
            'playlist_paths': None, # set of paths or None
        }
        self._sort_state = None  # (column_index, Qt.SortOrder) or None

        # Connect signals
        self._track_table.play_requested.connect(self._on_play_requested)
        self._track_table.selection_changed.connect(self._on_selection_changed)
        self._track_table.context_menu_requested.connect(self._on_context_menu)
        self._track_table.sort_requested.connect(self._on_sort_requested)

        center_layout.addWidget(self._track_table, stretch=1)

        # Debug panel (hidden by default, toggled with F10)
        self._debug_panel = DebugPanel(self)
        center_layout.addWidget(self._debug_panel)

        # Right panel: queue + play log in vertical splitter
        self._right_splitter = QSplitter(Qt.Vertical)

        self._queue_panel = QueuePanel()
        self._queue_panel.play_from_queue.connect(self._on_play_from_queue)
        self._queue_panel.save_as_playlist_requested.connect(self._save_queue_as_playlist)
        self._right_splitter.addWidget(self._queue_panel)

        self._play_log = PlayLogPanel()
        self._play_log.play_requested.connect(self._on_play_from_queue)
        self._play_log.add_to_queue_requested.connect(
            lambda idx: self._queue_panel.add(idx))
        self._play_log.jump_to_track.connect(self._jump_to_track_index)
        self._play_log.vote_requested.connect(self._vote_from_log)
        self._play_log.hide_track_requested.connect(self._hide_track)
        self._right_splitter.addWidget(self._play_log)

        self._right_splitter.setSizes([350, 250])
        self._right_splitter.setCollapsible(0, False)
        self._right_splitter.setCollapsible(1, False)

        # Volume strip — far right edge
        self._volume_strip = VolumeStrip(self)
        self._volume_strip.volume_changed.connect(self._on_volume_changed)
        self._volume_strip.mute_toggled.connect(self._toggle_mute)
        self._volume_strip.fade_hit_zero.connect(self._on_fade_hit_zero)
        self._volume_strip.debug_log.connect(self._debug_log)
        self._volume_strip.settings_requested.connect(
            lambda: self._open_settings(tab='Volume'))
        self._volume_strip.apply_config(self.config)

        self._volume_panel = VolumePanel(self._volume_strip, self)
        self._volume_panel.pull_fader.debug_log.connect(self._debug_log)
        self._volume_panel.pull_fader.volume_reset.connect(
            lambda: self._flash_vol_container(1000))
        self._volume_panel.pull_fader.apply_config(self.config)

        vol_container = QWidget()
        vol_container.setObjectName('VolContainer')
        vol_container.setStyleSheet(
            f'#VolContainer {{'
            f'  background-color: {COLORS["bg_dark"]};'
            f'  border-left: 1px solid {COLORS["border"]};'
            f'}}')
        self._vol_container = vol_container
        vcl = QVBoxLayout(vol_container)
        vcl.setContentsMargins(0, 0, 0, 0)
        vcl.setSpacing(0)
        vcl.addWidget(self._volume_panel, stretch=1)

        # Add to main splitter
        self._main_splitter.addWidget(self._sidebar)
        self._main_splitter.addWidget(self._center)
        self._main_splitter.addWidget(self._right_splitter)
        self._main_splitter.addWidget(vol_container)
        self._main_splitter.setSizes([120, 900, 280, 90])
        self._main_splitter.setStretchFactor(0, 0)
        self._main_splitter.setStretchFactor(1, 1)
        self._main_splitter.setStretchFactor(2, 0)
        self._main_splitter.setStretchFactor(3, 0)

        # Prevent any section from collapsing to zero on drag
        for i in range(self._main_splitter.count()):
            self._main_splitter.setCollapsible(i, False)

        # Sensible minimum widths so panels can't vanish
        self._sidebar.setMinimumWidth(80)
        self._center.setMinimumWidth(300)
        self._right_splitter.setMinimumWidth(160)
        vol_container.setMinimumWidth(vol_container.sizeHint().width() or 88)
        vol_container.setMaximumWidth(vol_container.sizeHint().width() or 88)

        # Defer full widget repainting until the handle is released
        # (prevents expensive continuous re-layouts on Windows)
        self._main_splitter.setOpaqueResize(False)
        self._right_splitter.setOpaqueResize(False)

    def _build_menu_bar(self):
        menu_bar = self.menuBar()

        # ── Active output indicator ─────────────────────
        # Owner-driven segmented Speaker|Headphones toggle.  Click emits
        # output_changed(which); we apply the routing in
        # _on_active_output_changed and only then commit the visual.
        from ui.active_output_indicator import ActiveOutputIndicator
        self._active_output_indicator = ActiveOutputIndicator(self)
        self._active_output_indicator.output_changed.connect(
            self._on_active_output_changed)

        # Replace the standard menu bar with a custom container that
        # absolutely-positions the indicator at the horizontal centre of
        # the window, regardless of how wide the menus are on the left.
        # A simple HBoxLayout with stretches centres in the *remaining*
        # space, which shifts as the menu bar grows — manual positioning
        # gives true window-centring.
        class _CenteringMenuContainer(QWidget):
            def __init__(self, mb, indicator, parent=None):
                super().__init__(parent)
                self._mb = mb
                self._indicator = indicator
                mb.setParent(self)
                indicator.setParent(self)

            def sizeHint(self):
                return self._mb.sizeHint().expandedTo(
                    self._indicator.sizeHint())

            def resizeEvent(self, _ev):
                w = self.width()
                h = max(self._mb.sizeHint().height(),
                        self._indicator.sizeHint().height())
                self.setFixedHeight(h)
                self._mb.setGeometry(0, 0, w, h)
                ind_w = self._indicator.sizeHint().width()
                ind_h = self._indicator.sizeHint().height()
                x = (w - ind_w) // 2
                y = (h - ind_h) // 2
                self._indicator.setGeometry(x, y, ind_w, ind_h)
                self._indicator.raise_()

        menu_container = _CenteringMenuContainer(
            menu_bar, self._active_output_indicator, self)
        self.setMenuWidget(menu_container)

        file_menu = menu_bar.addMenu('&File')

        add_files_action = QAction('Add &Files...', self)
        add_files_action.triggered.connect(self._add_files)
        file_menu.addAction(add_files_action)

        add_folder_action = QAction('Add F&older...', self)
        add_folder_action.triggered.connect(self._add_folder)
        file_menu.addAction(add_folder_action)

        rescan_action = QAction('&Rescan Library', self)
        rescan_action.triggered.connect(self._rescan_library)
        file_menu.addAction(rescan_action)

        open_lib_action = QAction('Open &Library Folder', self)
        open_lib_action.triggered.connect(self._open_library_folder)
        file_menu.addAction(open_lib_action)

        file_menu.addSeparator()
        settings_action = QAction('&Settings...', self)
        settings_action.setShortcut('Ctrl+,')
        settings_action.triggered.connect(self._open_settings)
        file_menu.addAction(settings_action)

        file_menu.addSeparator()
        quit_action = QAction('&Quit', self)
        quit_action.setShortcut(QKeySequence.Quit)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        view_menu = menu_bar.addMenu('&View')
        sidebar_action = QAction('Toggle &Sidebar', self)
        sidebar_action.setShortcut('F1')
        sidebar_action.triggered.connect(self._toggle_sidebar)
        view_menu.addAction(sidebar_action)

        right_action = QAction('Toggle &Right Panel', self)
        right_action.setShortcut('F2')
        right_action.triggered.connect(self._toggle_right_panel)
        view_menu.addAction(right_action)

        fullscreen_action = QAction('Toggle &Fullscreen', self)
        fullscreen_action.setShortcut('F11')
        fullscreen_action.triggered.connect(self._toggle_fullscreen)
        view_menu.addAction(fullscreen_action)

        view_menu.addSeparator()

        tagbar_action = QAction('Toggle &Tag Bar', self)
        tagbar_action.setShortcut('F3')
        tagbar_action.triggered.connect(self._toggle_tag_bar)
        view_menu.addAction(tagbar_action)

        searchbar_action = QAction('Toggle S&earch Bar', self)
        searchbar_action.setShortcut('F4')
        searchbar_action.triggered.connect(self._toggle_search_bar)
        view_menu.addAction(searchbar_action)

        view_menu.addSeparator()

        lite_action = QAction('&Lite Mode', self)
        lite_action.setShortcut('Ctrl+L')
        lite_action.triggered.connect(self._toggle_lite_mode)
        view_menu.addAction(lite_action)

        view_menu.addSeparator()

        self._waveform_action = QAction('&Waveform Scrub Bar', self)
        self._waveform_action.setCheckable(True)
        self._waveform_action.setChecked(self.config.waveform_enabled)
        self._waveform_action.triggered.connect(self._toggle_waveform_scrub)
        view_menu.addAction(self._waveform_action)

        wf_settings_action = QAction('Waveform Se&ttings', self)
        wf_settings_action.triggered.connect(self._toggle_waveform_settings)
        view_menu.addAction(wf_settings_action)

        view_menu.addSeparator()

        self._show_hidden_genres_action = QAction('Show &Hidden Genres', self)
        self._show_hidden_genres_action.setCheckable(True)
        self._show_hidden_genres_action.setChecked(False)
        self._show_hidden_genres_action.triggered.connect(self._toggle_show_hidden_genres)
        view_menu.addAction(self._show_hidden_genres_action)

        self._show_hidden_tracks_action = QAction('Show Hidden &Tracks', self)
        self._show_hidden_tracks_action.setCheckable(True)
        self._show_hidden_tracks_action.setChecked(False)
        self._show_hidden_tracks_action.triggered.connect(self._toggle_show_hidden_tracks)
        view_menu.addAction(self._show_hidden_tracks_action)

        view_menu.addSeparator()

        # Track List submenu
        track_list_menu = view_menu.addMenu('Track &List')

        default_layout_action = QAction('&Default Layout', self)
        default_layout_action.triggered.connect(self._reset_track_list_default)
        track_list_menu.addAction(default_layout_action)

        show_all_cols_action = QAction('Show &All Columns', self)
        show_all_cols_action.triggered.connect(self._show_all_columns)
        track_list_menu.addAction(show_all_cols_action)

        # ── Audio menu ──────────────────────────────────
        audio_menu = menu_bar.addMenu('&Audio')
        self._audio_main_sub = audio_menu.addMenu('Main &Output')
        self._audio_preview_sub = audio_menu.addMenu('&Preview Output')
        self._refresh_audio_device_menus()

        tools_menu = menu_bar.addMenu('&Tools')

        rq_action = QAction('Random &Queue Generator...', self)
        rq_action.triggered.connect(self._random_queue_dialog)
        tools_menu.addAction(rq_action)

        scan_missing_action = QAction('Scan for &Missing Files', self)
        scan_missing_action.triggered.connect(self._scan_missing_files)
        tools_menu.addAction(scan_missing_action)

        unhide_present_action = QAction('&Unhide Tracks Present on Disk', self)
        unhide_present_action.triggered.connect(self._unhide_present_files)
        tools_menu.addAction(unhide_present_action)

        tools_menu.addSeparator()

        audit_action = QAction('&Audit Log...', self)
        audit_action.triggered.connect(self._show_audit_log)
        tools_menu.addAction(audit_action)

        # ── Debug menu ──────────────────────────────────
        debug_menu = menu_bar.addMenu('&Debug')

        debug_log_action = QAction('Debug &Log Panel', self)
        debug_log_action.setShortcut('F10')
        debug_log_action.triggered.connect(self._toggle_debug_panel)
        debug_menu.addAction(debug_log_action)

        debug_menu.addSeparator()

        force_scan_action = QAction('Force &Scan Audio Devices', self)
        force_scan_action.triggered.connect(self._debug_force_scan_devices)
        debug_menu.addAction(force_scan_action)

        device_status_action = QAction('Audio Device &Status...', self)
        device_status_action.triggered.connect(self._debug_show_device_dialog)
        debug_menu.addAction(device_status_action)

        clear_overrides_action = QAction(
            '&Clear Forced-Absent Overrides', self)
        clear_overrides_action.triggered.connect(
            self._debug_clear_device_overrides)
        debug_menu.addAction(clear_overrides_action)

        debug_menu.addSeparator()

        beep_all_action = QAction('🔊 &Beep All Audio Devices', self)
        beep_all_action.triggered.connect(self._debug_beep_all_devices)
        debug_menu.addAction(beep_all_action)

        # Per-device beep submenu — populated dynamically just before
        # it's shown so it always reflects current OutputManager state.
        self._beep_device_menu = debug_menu.addMenu('🔊 Beep &Device')
        self._beep_device_menu.aboutToShow.connect(
            self._populate_beep_device_menu)

    def _populate_beep_device_menu(self):
        """Rebuild the 'Beep Device' submenu from current device list."""
        self._beep_device_menu.clear()
        for dev in self._output_mgr.devices():
            action = QAction(dev.label(), self)
            action.setEnabled(dev.is_usable())
            action.triggered.connect(
                lambda _checked=False, d=dev: self._output_mgr.play_test_beep(d))
            self._beep_device_menu.addAction(action)

    def _build_status_bar(self):
        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._track_count_lbl = QLabel('0 tracks')
        self._status_bar.addWidget(self._track_count_lbl)

        self._scan_progress = QProgressBar()
        self._scan_progress.setFixedWidth(200)
        self._scan_progress.setFixedHeight(16)
        self._scan_progress.setTextVisible(True)
        self._scan_progress.hide()
        self._status_bar.addWidget(self._scan_progress)

        self._perf_lbl = QLabel('')
        self._perf_lbl.setStyleSheet(f'color: {COLORS["fg_very_dim"]};')
        self._status_bar.addPermanentWidget(self._perf_lbl)

    # ── Data loading ─────────────────────────────────────

    @perf.track
    def _load_tracks(self):
        """Load all tracks from DB and populate the table model."""
        splash = self._splash

        # Throttle splash updates: at most ~5 per second to avoid the
        # repaint+processEvents round-trip dominating load time.
        last_update = [0.0]

        def _on_progress(current, total):
            if splash is None:
                return
            now = time.monotonic()
            # Always show the final tick; otherwise rate-limit
            if current < total and (now - last_update[0]) < 0.2:
                return
            last_update[0] = now
            splash.set_status_text(f'Loading tracks ({current:,} / {total:,})')
            from PySide6.QtWidgets import QApplication
            QApplication.processEvents()

        tracks, voters, genres = self.db.load_all_tracks(progress_cb=_on_progress)
        self._debug_log('INFO', f'Loaded {len(tracks)} tracks from database')
        self.all_voters = voters
        self.genres = genres

        # Annotate each entry with its playlist index and absolute path
        abs_fn = lambda p: os.path.join(self.config.library_root, p) if self.config.library_root and not os.path.isabs(p) else p
        self.playlist = []
        self._path_set = set()
        self._path_to_idx = {}
        for i, entry in enumerate(tracks):
            entry['_playlist_idx'] = i
            entry['_abs_path'] = abs_fn(entry['path'])
            self.playlist.append(entry)
            self._path_set.add(entry['path'])
            self._path_to_idx[entry['path']] = i

        # ── Fast-path initial render ───────────────────────
        # At startup all filter dropdowns are at their neutral values, so
        # the only predicate that actually rejects anything is the hidden
        # flag. Skip the full _apply_filters pipeline (which iterates 7000
        # rows running ~10 no-op checks each) and feed the model directly.
        if self._show_hidden_tracks:
            initial = list(self.playlist)
        else:
            initial = [e for e in self.playlist if not e.get('hidden')]
        self._track_model.set_tracks(initial)

        # Apply visible columns from config
        if self.config.visible_columns:
            self._track_table.set_visible_columns(self.config.visible_columns)

        self._update_track_count()
        self._lbl_now_playing.setText(f'{len(self.playlist)} tracks loaded')

        # Populate search bar dropdowns (cheap; needed before user types)
        self._search_bar.set_voters(self.all_voters)
        if hasattr(self.config, 'length_filter_durations') and self.config.length_filter_durations:
            opts = [label for label, lo, hi in self.config.length_filter_durations]
            self._search_bar.set_length_options(opts)

        # ── Defer secondary panels until after the window has painted ──
        # Sidebar/tag bar/queue/play-log population is not needed for the
        # first paint and can take a noticeable chunk of time on large
        # libraries (esp. play_log.load which builds a 500-row tree).
        QTimer.singleShot(0, self._populate_secondary_panels)

    def _populate_secondary_panels(self):
        """Populate sidebar, tag bar, queue panel and play log.

        Called via QTimer.singleShot from _load_tracks so the main window
        and track table can paint immediately. Safe to call again — each
        widget's setter replaces its contents.
        """
        # Sidebar
        self._sidebar.set_genre_data(
            self.genres, self._genre_counts(), self.config.hidden_genres)
        self._sidebar.set_playlist_data(
            self.config.playlists, self.config.smart_playlists)

        if self.config.all_tags:
            self._sidebar.set_all_tags(self.config.all_tags)

        # Tag bar
        if self.config.all_tags:
            self._tag_bar.set_tags(self.config.all_tags, self.config.tag_rows)

        # Share one DB connection across the remaining startup queries
        # (load_queue + play_log.load → get_play_log) to avoid the
        # connect/pragma overhead of opening two separate connections.
        with self.db.shared_connection():
            # Set up queue panel and restore persisted queue
            self._queue_panel.set_playlist(self.playlist)
            saved_paths = self.db.load_queue()
            if saved_paths:
                restored = [self._path_to_idx[p] for p in saved_paths
                            if p in self._path_to_idx]
                if restored:
                    self._queue_panel.set_queue(restored)

            # Load play log (last — it's the heaviest)
            self._play_log.set_path_map(self._path_to_idx)
            self._play_log.set_playlist(self.playlist)
            self._play_log.set_voters(self.all_voters)
            self._play_log.set_db(self.db)
            self._play_log.load(self.db)

    def _genre_counts(self):
        """Return {genre_name: track_count} from self.playlist."""
        counts = {}
        for entry in self.playlist:
            g = entry.get('genre', 'Unknown')
            counts[g] = counts.get(g, 0) + 1
        return counts

    def _update_track_count(self):
        total = len(self.playlist)
        shown = self._track_model.rowCount()
        if shown == total:
            self._track_count_lbl.setText(f'{total} tracks')
        else:
            self._track_count_lbl.setText(f'{shown} of {total} tracks')

    # ── Filtering + sorting (pure Python) ────────────────

    @perf.track
    def _apply_filters(self):
        """Filter + sort self.playlist in pure Python, update the model."""
        fs = self._filter_state
        result = []

        # Pre-compute date boundaries once (not per-row)
        need_dates = (fs['first_played'] != 'All'
                      or fs['last_played'] != 'All'
                      or fs['file_created'] != 'All'
                      or fs['date_added'] != 'All')
        if need_dates:
            today = datetime.now().date()
            week_ago = today - timedelta(days=7)
            month_ago = today - timedelta(days=30)
        else:
            today = week_ago = month_ago = None

        playlist_paths = fs['playlist_paths']
        genre_filter = fs['genre']
        active_tags = fs['tags']
        rating_threshold = fs['rating']
        liked_by = fs['liked_by']
        length_label = fs['length_label']
        length_range = fs['length_range']
        search_tokens = fs['search_tokens']
        fp_filter = fs['first_played']
        lp_filter = fs['last_played']
        fc_filter = fs['file_created']
        da_filter = fs['date_added']

        for entry in self.playlist:
            # Hidden track filter
            if entry.get('hidden') and not self._show_hidden_tracks:
                continue

            # Playlist filter
            if playlist_paths is not None:
                if entry['path'] not in playlist_paths:
                    continue

            # Genre filter
            if genre_filter is not None:
                if entry.get('genre') not in genre_filter:
                    continue

            # Tag filter
            if active_tags:
                track_tags = entry.get('tags')
                if not track_tags or not active_tags.intersection(track_tags):
                    continue

            # Rating filter
            if rating_threshold is not None:
                op, val = rating_threshold
                rating = entry.get('rating', 0)
                if op == '>=' and rating < val:
                    continue
                elif op == '<=' and rating > val:
                    continue
                elif op == '=' and rating != val:
                    continue

            # Liked-by filter
            if liked_by:
                if liked_by not in entry.get('liked_by', set()):
                    continue

            # Date filters
            if need_dates:
                skip = False
                for field_key, filter_val in [
                    ('first_played', fp_filter),
                    ('last_played', lp_filter),
                    ('file_created', fc_filter),
                    ('added_at', da_filter),
                ]:
                    if filter_val == 'All':
                        continue
                    raw = entry.get(field_key)
                    try:
                        d = datetime.fromisoformat(raw).date() if raw else None
                    except Exception:
                        d = None
                    if filter_val == 'Today' and (not d or d != today):
                        skip = True; break
                    if filter_val == 'This Week' and (not d or d < week_ago):
                        skip = True; break
                    if filter_val == 'This Month' and (not d or d < month_ago):
                        skip = True; break
                if skip:
                    continue

            # Length filter
            if length_label != 'All':
                lo, hi = length_range
                track_len = entry.get('length')
                if track_len is None:
                    continue
                if lo is not None and hi is not None and not (lo <= track_len < hi):
                    continue
                elif lo is not None and hi is None and track_len < lo:
                    continue
                elif hi is not None and lo is None and track_len >= hi:
                    continue

            # Search filter
            if search_tokens:
                title_lower = (entry.get('title') or entry.get('basename', '')).lower()
                artist_lower = (entry.get('artist') or '').lower()
                album_lower = (entry.get('album') or '').lower()
                genre_lower = (entry.get('genre') or '').lower()
                comment_lower = (entry.get('comment') or '').lower()
                tags_lower = ' '.join(entry.get('tags', [])).lower()
                liked_lower = ' '.join(entry.get('liked_by', set())).lower()
                path_lower = entry.get('path', '').lower()
                all_text = f'{title_lower} {artist_lower} {album_lower} {genre_lower} {comment_lower} {tags_lower} {liked_lower} {path_lower}'

                skip = False
                for field_fn, term in search_tokens:
                    if field_fn is not None:
                        if term not in field_fn(entry):
                            skip = True; break
                    else:
                        if term not in all_text:
                            skip = True; break
                if skip:
                    continue

            result.append(entry)

        # Sort
        if self._sort_state:
            col, order = self._sort_state
            reverse = (order == Qt.DescendingOrder)
            result.sort(key=lambda e: _sort_value(e, col), reverse=reverse)

        # Update the model
        self._track_model.set_tracks(result)
        self._update_track_count()

    def _on_sort_requested(self, column, order):
        """Handle column header click — sort the filtered list."""
        self._sort_state = (column, order)
        self._apply_filters()

    # ── Add files / folders ──────────────────────────────

    def _rel_path(self, abs_path):
        """Path as stored in the DB: relative to library_root when the file
        is inside it, otherwise the absolute path (also avoids the
        cross-drive ValueError from os.path.relpath on Windows)."""
        root = self.config.library_root
        if not root:
            return abs_path
        try:
            ap = os.path.normcase(os.path.abspath(abs_path))
            rp = os.path.normcase(os.path.abspath(root))
            if os.path.commonpath([ap, rp]) == rp:
                return os.path.relpath(abs_path, root)
        except ValueError:
            pass
        return abs_path

    def _abs_path(self, rel_path):
        """Convert a relative path back to absolute."""
        if not self.config.library_root:
            return rel_path
        if os.path.isabs(rel_path):
            return rel_path
        return os.path.join(self.config.library_root, rel_path)

    def _add_path(self, abs_path):
        """Add a single track by absolute path. Returns True if new."""
        rel = self._rel_path(abs_path)
        if rel in self._path_set:
            return False

        title = os.path.basename(abs_path)
        genre, artist, album, comment, length = 'Unknown', '', '', '', None

        try:
            from mutagen import File as MutagenFile
            tags = MutagenFile(abs_path, easy=True)
            if tags is not None:
                title = tags.get('title', [title])[0]
                genre = tags.get('genre', [genre])[0]
                artist = tags.get('artist', [''])[0] or ''
                album = tags.get('album', [''])[0] or ''
                comment = str(tags.get('comment', [''])[0] or '')
            audio = MutagenFile(abs_path)
            if audio is not None and audio.info is not None:
                length = audio.info.length
        except Exception:
            pass

        entry = {
            'path': rel, 'title': title, 'basename': os.path.basename(abs_path),
            'artist': artist, 'album': album, 'genre': genre, 'comment': comment,
            'length': length, 'tags': [], 'rating': 0,
            'liked_by': set(), 'disliked_by': set(),
            'likes': 0, 'dislikes': 0, 'score': 50,
        }

        idx = len(self.playlist)
        entry['_playlist_idx'] = idx
        entry['_abs_path'] = abs_path
        self.playlist.append(entry)
        self._path_set.add(rel)
        self._path_to_idx[rel] = idx
        self.genres.add(genre)

        stats = self.db.ensure_track(rel, title, genre, comment, length, artist, album)
        entry['play_count'] = stats[0]
        entry['first_played'] = stats[1]
        entry['last_played'] = stats[2]
        entry['file_created'] = stats[3]
        entry['added_at'] = getattr(self.db, '_last_added_at', None)
        if stats[4] is not None:
            entry['length'] = stats[4]
        return True

    def _rescan_library(self):
        """File > Rescan Library: add files under library_root not yet in DB."""
        root = self.config.library_root
        if not root or not os.path.isdir(root):
            QMessageBox.information(
                self, 'Library folder not set',
                'Set a valid library folder in Settings first.')
            return
        if getattr(self, '_rescan_worker', None) is not None:
            return
        self._lbl_now_playing.setText('Rescanning library\u2026')
        worker = _LibraryWalkWorker(root, set(self._path_set),
                                    self._AUDIO_EXTS, self._rel_path, self)
        self._rescan_worker = worker
        worker.found.connect(self._on_rescan_found)
        worker.start()

    def _on_rescan_found(self, paths):
        self._rescan_worker = None
        if not paths:
            self._debug_log('INFO', 'Rescan: no new files found')
            self._lbl_now_playing.setText('Rescan complete: no new files')
            return
        self._debug_log('INFO', f'Rescan: found {len(paths)} new file(s) on disk')
        new_entries = self._add_paths_with_progress(paths, 'Rescan')
        self._refresh_after_add(new_entries)
        self._lbl_now_playing.setText(
            f'Rescan complete: {len(new_entries)} new tracks')

    def _add_paths_with_progress(self, paths, source='Add'):
        """Add many files, showing a status-bar progress bar and logging
        each file added. Returns the list of new playlist entries."""
        from PySide6.QtWidgets import QApplication
        total = len(paths)
        progress = QProgressBar()
        progress.setRange(0, total)
        progress.setFixedWidth(200)
        self._status_bar.addWidget(progress)
        new_entries = []
        for i, path in enumerate(paths, 1):
            if self._add_path(path):
                new_entries.append(self.playlist[-1])
                self._debug_log('INFO', f'{source}: added {self._rel_path(path)}')
            progress.setValue(i)
            if i % 25 == 0 or i == total:
                QApplication.processEvents()
        self._status_bar.removeWidget(progress)
        progress.deleteLater()
        self._debug_log('INFO', f'{source}: {len(new_entries)} new track(s) added')
        return new_entries

    def _refresh_after_add(self, new_entries):
        """Refresh genre sidebar + table after adding tracks, and bring the
        first new track into view (new tracks sit at the end of an unsorted
        list, so they'd otherwise look like they hadn't appeared)."""
        if not new_entries:
            return
        self._sidebar.set_genre_data(
            self.genres, self._genre_counts(), self.config.hidden_genres)
        self._apply_filters()
        self._track_table.jump_to_playlist_index(
            new_entries[0]['_playlist_idx'])

    def _open_library_folder(self):
        """File > Open Library Folder: reveal library_root in file manager."""
        root = self.config.library_root
        if not root or not os.path.isdir(root):
            QMessageBox.information(
                self, 'Library folder not set',
                'Set a valid library folder in Settings first.')
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(root))

    def _add_files(self):
        """File > Add Files... dialog."""
        files, _ = QFileDialog.getOpenFileNames(
            self, 'Select audio files', '',
            'Audio Files (*.mp3 *.wav *.ogg *.flac);;All Files (*)')
        if not files:
            return
        new_entries = self._add_paths_with_progress(list(files), 'Add Files')
        self._refresh_after_add(new_entries)
        self._lbl_now_playing.setText(f'{len(new_entries)} file(s) added')

    @perf.track
    def _add_folder(self):
        """File > Add Folder... dialog."""
        folder = QFileDialog.getExistingDirectory(self, 'Select folder')
        if not folder:
            return
        exts = ('.mp3', '.wav', '.ogg', '.flac')
        self._lbl_now_playing.setText('Scanning folder\u2026')

        audio_files = []
        for root, _, filenames in os.walk(folder):
            for name in filenames:
                if name.lower().endswith(exts):
                    audio_files.append(os.path.join(root, name))

        total = len(audio_files)
        if total == 0:
            QMessageBox.information(self, 'No files',
                                    'No supported audio files found in folder.')
            self._lbl_now_playing.setText('Not Playing')
            return

        new_entries = self._add_paths_with_progress(audio_files, 'Add Folder')
        self._refresh_after_add(new_entries)
        self._lbl_now_playing.setText(f'Added {len(new_entries)} tracks')

    # ── Connect transport bar signals ───────────────────

    def _connect_transport(self):
        t = self._transport
        t.play_pause_clicked.connect(self._play_pause)
        t.countdown_play_requested.connect(self._countdown_play)
        t.stop_clicked.connect(self._stop)
        t.scrub_released.connect(self._on_scrub_released)
        t.speed_up_clicked.connect(self._speed_up)
        t.speed_down_clicked.connect(self._speed_down)
        t.speed_reset_clicked.connect(self._speed_reset)
        t.auto_reset_speed_changed.connect(self._on_auto_reset_speed)

    # ── Connect search / filter bar ─────────────────────

    def _connect_search_bar(self):
        sb = self._search_bar
        sb.search_changed.connect(self._on_search_changed)
        sb.rating_changed.connect(self._on_rating_filter)
        sb.liked_by_changed.connect(self._on_liked_by_filter)
        sb.first_played_changed.connect(
            lambda v: self._on_date_filter('first_played', v))
        sb.last_played_changed.connect(
            lambda v: self._on_date_filter('last_played', v))
        sb.file_created_changed.connect(
            lambda v: self._on_date_filter('file_created', v))
        sb.date_added_changed.connect(
            lambda v: self._on_date_filter('date_added', v))
        sb.length_changed.connect(self._on_length_filter)
        sb.filters_reset.connect(self._on_filters_reset)

    # ── Connect sidebar ─────────────────────────────────

    def _connect_sidebar(self):
        sb = self._sidebar
        sb.genre_selected.connect(self._on_genre_selected)
        sb.genre_hidden.connect(self._on_genre_hidden)
        sb.genre_unhidden.connect(self._on_genre_unhidden)
        sb.genre_rename_requested.connect(self._on_genre_rename_requested)
        sb.playlist_selected.connect(self._on_playlist_selected)
        sb.playlist_changed.connect(self._on_playlist_changed)
        sb.smart_playlist_changed.connect(self._on_smart_playlist_changed)
        sb.smart_playlist_evaluate.connect(self._on_smart_playlist_evaluate)

    def _on_search_changed(self, tokens):
        self._filter_state['search_tokens'] = tokens
        self._apply_filters()

    def _on_rating_filter(self, threshold):
        self._filter_state['rating'] = threshold
        self._apply_filters()

    def _on_liked_by_filter(self, voter):
        self._filter_state['liked_by'] = voter
        self._apply_filters()

    def _on_date_filter(self, which, value):
        self._filter_state[which] = value
        self._apply_filters()

    def _on_length_filter(self, label, lo, hi):
        if label == 'All':
            self._filter_state['length_label'] = 'All'
            self._filter_state['length_range'] = (None, None)
        else:
            # Look up (lo, hi) from config by label
            for cfg_label, cfg_lo, cfg_hi in self.config.length_filter_durations:
                if cfg_label == label:
                    self._filter_state['length_label'] = label
                    self._filter_state['length_range'] = (cfg_lo, cfg_hi)
                    break
        self._apply_filters()

    def _on_filters_reset(self):
        self._filter_state = {
            'genre': None,
            'tags': set(),
            'search_tokens': [],
            'rating': None,
            'liked_by': None,
            'first_played': 'All',
            'last_played': 'All',
            'file_created': 'All',
            'date_added': 'All',
            'length_label': 'All',
            'length_range': (None, None),
            'playlist_paths': None,
        }
        self._apply_filters()

    # ── Sidebar handlers ─────────────────────────────────

    def _on_genre_selected(self, genres):
        """genres is a set of genre strings, or None for All."""
        self._filter_state['genre'] = genres
        self._apply_filters()

    def _on_genre_hidden(self, genre):
        """A genre was hidden via sidebar context menu — persist."""
        self.config.hidden_genres.add(genre)
        self.config.save()

    def _on_genre_unhidden(self, genre):
        """A genre was unhidden via sidebar context menu — persist."""
        self.config.hidden_genres.discard(genre)
        self.config.save()

    def _on_genre_rename_requested(self, old_genre, new_genre):
        """Rename all tracks from old_genre to new_genre (DB + file metadata)."""
        # Collect affected tracks
        affected = [(e['path'], e.get('_abs_path', ''))
                     for e in self.playlist if e.get('genre') == old_genre]
        if not affected:
            return

        reply = QMessageBox.question(
            self, 'Rename Genre',
            f'Rename {len(affected)} track(s) from "{old_genre}" '
            f'to "{new_genre}"?\n\n'
            f'This will update the database and the metadata\n'
            f'in the original audio files.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return

        # Progress dialog
        prog = QProgressDialog(
            f'Renaming genre to "{new_genre}"…', 'Cancel', 0, len(affected), self)
        prog.setWindowTitle('Renaming Genre')
        prog.setMinimumDuration(0)
        prog.setModal(True)
        prog.setValue(0)

        # Worker thread
        worker = _GenreRenameWorker(affected, new_genre, self.db, self)
        self._genre_rename_worker = worker   # prevent GC

        errors = []

        def on_progress(current, total):
            if prog.wasCanceled():
                worker.terminate()
                return
            prog.setValue(current)

        def on_error(msg):
            errors.append(msg)
            self._debug_log('WARN', msg)

        def on_finished(updated_count):
            prog.close()
            # Update all in-memory playlist entries
            for entry in self.playlist:
                if entry.get('genre') == old_genre:
                    entry['genre'] = new_genre
            # Update genre set
            self.genres.discard(old_genre)
            self.genres.add(new_genre)
            # If old genre was hidden, transfer to new
            if old_genre in self.config.hidden_genres:
                self.config.hidden_genres.discard(old_genre)
                self.config.hidden_genres.add(new_genre)
                self.config.save()
            # Refresh sidebar + table
            self._sidebar.set_genre_data(
                self.genres, self._genre_counts(),
                self.config.hidden_genres)
            self._apply_filters()
            self._genre_rename_worker = None

            if errors:
                QMessageBox.warning(
                    self, 'Genre Rename',
                    f'Renamed to "{new_genre}" with '
                    f'{len(errors)} error(s).\n'
                    f'Check debug log for details.')
            else:
                self._debug_log('INFO',
                    f'Genre rename complete: {len(affected)} tracks '
                    f'"{old_genre}" → "{new_genre}" '
                    f'({updated_count} files updated)')

        worker.progress.connect(on_progress)
        worker.error.connect(on_error)
        worker.finished_ok.connect(on_finished)
        worker.start()

    def _on_playlist_selected(self, paths):
        """paths is a set of file paths, or None for All Tracks."""
        self._filter_state['playlist_paths'] = paths
        self._apply_filters()

    def _on_playlist_changed(self):
        """A playlist was created/renamed/deleted — persist to config."""
        self.config.playlists = self._sidebar._playlists
        self.config.save()

    def _save_queue_as_playlist(self, name, paths):
        """Create a new playlist from the current queue contents."""
        if name in self._sidebar._playlists:
            QMessageBox.warning(
                self, 'Name Conflict',
                f'A playlist named "{name}" already exists.')
            return
        self._sidebar._playlists[name] = list(paths)
        self._sidebar._refresh_playlist_list()
        self._sidebar.playlist_changed.emit()
        self._lbl_now_playing.setText(f'Queue saved as "{name}"')

    def _on_smart_playlist_changed(self):
        """A smart playlist was created/edited/deleted — persist to config."""
        self.config.smart_playlists = self._sidebar.get_smart_playlists()
        self.config.save()

    def _on_smart_playlist_evaluate(self, name):
        """Evaluate a smart playlist's rules and apply as a filter."""
        from core.smart_playlist import collect_matching_paths
        sp = self.config.smart_playlists.get(name)
        if not sp:
            self._filter_state['playlist_paths'] = None
            self._apply_filters()
            return
        paths = collect_matching_paths(
            self.playlist, sp['rules'], sp.get('match', 'all'))
        self._filter_state['playlist_paths'] = set(paths)
        self._apply_filters()
        self._debug_log('INFO',
                        f'Smart playlist "{name}": {len(paths)} tracks matched')

    # ── Tag bar handler ──────────────────────────────────

    def _on_tags_changed(self, active_tags):
        """Handle tag toggle — active_tags is a set (empty = show all)."""
        self._filter_state['tags'] = active_tags
        self._apply_filters()

    # ── VLC helpers ──────────────────────────────────────

    def _vlc_mp(self):
        """Shortcut to the underlying media player.  Returns the
        cached wrapper so identity is stable (see __init__ for why)."""
        return self._main_mp

    def _active_sink_id(self) -> str:
        """The pulse sink id the MAIN transport should currently be on,
        respecting the active-output indicator (speaker vs headphones).

        Returns '' (system default) only if the configured device is
        empty — falling back to whatever PA picks is better than dead
        audio.
        """
        if self.config.active_output == 'headphones':
            return self.config.preview_audio_device or ''
        return self.config.main_audio_device or ''

    def _sync_vlc_volume(self):
        """Push the current slider volume into VLC.

        Called shortly after play() because VLC sometimes ignores
        audio_set_volume until the media pipeline is running.
        """
        vol = self._volume_strip.volume_slider.value()
        self._vlc_mp().audio_set_volume(vol)

    @perf.track
    def _load(self, index):
        """Prepare VLC to play playlist[index]. Returns True on success."""
        if index is None or index < 0 or index >= len(self.playlist):
            return False
        path = self.playlist[index]['_abs_path']
        if not os.path.isfile(path):
            title = self.playlist[index].get('title', os.path.basename(path))
            QMessageBox.warning(self, 'File not found',
                                f'Cannot play \u201c{title}\u201d\n\n'
                                f'The file no longer exists:\n{path}')
            return False
        try:
            media = self.vlc_instance.media_new(path)
            self.vlc_media_list = self.vlc_instance.media_list_new()
            self.vlc_media_list.add_media(media)
            # Stop any current playback before switching media list,
            # otherwise the list player may ignore the new list.
            self.vlc_player.stop()
            self.vlc_player.set_media_list(self.vlc_media_list)
            self.current_index = index
            self._track_model.set_now_playing(index)
            self._track_table.jump_to_playlist_index(index)
            self._start_waveform(index)
            return True
        except Exception as e:
            QMessageBox.critical(self, 'Error', f'Could not load {path}: {e}')
            return False

    def _update_now_playing(self, text=None):
        """Update the now-playing label and genre badge."""
        if text:
            self._lbl_now_playing.setText(text)
            self._lbl_genre.setText('')
        elif self.current_index is not None:
            entry = self.playlist[self.current_index]
            title = entry.get('title', entry.get('basename', ''))
            genre = entry.get('genre', '')
            self._lbl_now_playing.setText(title)
            if genre and genre != 'Unknown':
                self._lbl_genre.setText(f'  {genre}  ')
            else:
                self._lbl_genre.setText('')
        else:
            self._lbl_now_playing.setText('Not Playing')
            self._lbl_genre.setText('')

    @perf.track
    def _record_play_immediate(self):
        """Record the play for the current track and update the table row."""
        if self.current_index is None:
            return
        path = self.playlist[self.current_index]['path']
        # Tag the play with the active output so analytics can later
        # distinguish "real" speaker plays from headphone preview/cue
        # plays.  Today this is only ever 'speaker' in practice (the
        # main transport always plays via the active output, and the
        # forthcoming PreviewDialog will route directly to headphones
        # without writing to track_plays at all).
        via = getattr(self.config, 'active_output', 'speaker') or 'speaker'
        stats = self.db.record_play(path, via=via)
        if stats:
            entry = self.playlist[self.current_index]
            entry['play_count'] = stats[0]
            entry['first_played'] = stats[1]
            entry['last_played'] = stats[2]
        self._track_model.update_row(self.current_index)
        self._play_log.refresh()
        # Auto-select the just-played track in the play log
        if self.current_index is not None:
            path = self.playlist[self.current_index]['path']
            self._play_log.select_track(path)

    # ── Playback controls ────────────────────────────────

    def _play_pause(self):
        """Toggle play / pause / start."""
        # Currently playing → pause
        if self.is_playing and not self.is_paused:
            self.vlc_player.pause()
            self.is_paused = True
            self.is_playing = False
            self._last_action = 'paused'
            self._transport.set_playing_state(False)
            self._update_now_playing()
            return

        # Currently paused → resume
        if self.is_paused:
            self.vlc_player.play()
            QTimer.singleShot(50, self._sync_vlc_volume)
            self.is_paused = False
            self.is_playing = True
            self._last_action = 'playing'
            self._play_started_at = time.time()
            self._transport.set_playing_state(True)
            self._update_now_playing()
            return

        # Nothing playing → start
        if not self.playlist:
            QMessageBox.information(self, 'No tracks', 'Add some audio files first.')
            return
        if self.current_index is None:
            self.current_index = 0

        self._play_index(self.current_index)

    def _countdown_play(self, seconds):
        """Pause for *seconds* then start playback, updating the play button."""
        if hasattr(self, '_countdown_timer') and self._countdown_timer is not None:
            self._countdown_timer.stop()
        self._countdown_remaining = seconds
        self._transport.btn_play.setText(f'{seconds}')
        self._transport.btn_play.setIcon(qta.icon('mdi6.timer-outline', color='white'))
        self._countdown_timer = QTimer(self)
        self._countdown_timer.setInterval(1000)
        self._countdown_timer.timeout.connect(self._countdown_tick)
        self._countdown_timer.start()

    def _countdown_tick(self):
        self._countdown_remaining -= 1
        if self._countdown_remaining <= 0:
            self._countdown_timer.stop()
            self._countdown_timer = None
            self._transport.btn_play.setText('')
            self._play_pause()
        else:
            self._transport.btn_play.setText(f'{self._countdown_remaining}')

    @perf.track
    def _play_index(self, index):
        """Load and start playing a specific playlist index."""
        # Auto-close preview when main player starts a new track
        self._close_preview()
        if not self._load(index):
            return
        try:
            self.vlc_player.play()
            QTimer.singleShot(50, self._sync_vlc_volume)
            self._debug_log('INFO', f'Playing #{index}: {self.playlist[index].get("title", "?")}')
            self.is_playing = True
            self.is_paused = False
            self._last_action = 'playing'
            self._play_started_at = time.time()
            self._consecutive_skips = 0
            self._record_play_immediate()
            self._transport.set_playing_state(True)
            self._update_now_playing()
            self._apply_eq_for_current()
        except Exception as e:
            QMessageBox.critical(self, 'Playback error', str(e))

    def _stop(self):
        """Stop playback."""
        self._cancel_waveform()
        self.vlc_player.stop()
        self.is_playing = False
        self.is_paused = False
        self._last_action = 'stopped'
        self._transport.reset_display()
        self._lbl_now_playing.setText('')
        self._lbl_genre.setText('')

    def _flash_vol_container(self, duration_ms=1000):
        """Briefly glow the entire volume area with the orange reset colour."""
        self._vol_container.setStyleSheet(
            f'#VolContainer {{'
            f'  background-color: #5c2d00;'
            f'  border-left: 2px solid {COLORS["orange"]};'
            f'}}')

        def _revert():
            self._vol_container.setStyleSheet(
                f'#VolContainer {{'
                f'  background-color: {COLORS["bg_dark"]};'
                f'  border-left: 1px solid {COLORS["border"]};'
                f'}}')

        QTimer.singleShot(duration_ms, _revert)

    def _on_fade_hit_zero(self):
        """Fade reached zero — stop playback, activate mute, show banner."""
        self._debug_log('INFO', 'Fade hit zero → stop + mute + banner')

        # Stop playback, glow the stop button
        self._transport.flash_stop_button(1500)
        self._stop()

        # Activate mute state (so mute button can be used to unmute)
        self._muted = True
        self._pre_mute_vol = 100   # will jump to 100 on unmute
        self._volume_strip.set_mute_icon(True)

        # Snap pull fader back if user isn't still holding it
        self._volume_panel.pull_fader.on_fade_hit_zero()

        # Show banner between transport and search row
        banner = ToastBanner(
            'Fade finished — play next track?',
            [('Play Next', 'next'), ('No Thanks', 'dismiss')],
            parent=self._center,
        )
        center_layout = self._center.layout()
        transport_idx = center_layout.indexOf(self._transport)
        center_layout.insertWidget(transport_idx + 1, banner)
        banner.show()

        def _on_banner_click(key):
            if key == 'next':
                self._debug_log('INFO', 'Fade banner → playing next track')
                # Unmute and reset volume so the next track is audible
                self._muted = False
                self._volume_strip.set_mute_icon(False)
                self._volume_strip.set_volume(100)
                self._vlc_mp().audio_set_volume(100)
                self._volume_strip.volume_slider.flash_glow(1000)
                self._flash_vol_container(1000)
                self._next_track()

        banner.button_clicked.connect(_on_banner_click)

    @perf.track
    def _next_track(self):
        """Advance to the next track (queue-aware)."""
        if not self.playlist:
            return
        # Auto-reset speed if enabled
        if self._auto_reset_speed and abs(self._speed - 1.0) > 0.05:
            self._speed_reset()

        # Check play queue first
        nxt = self._queue_panel.pop_next()
        if nxt is None:
            if self.current_index is not None:
                nxt = (self.current_index + 1) % len(self.playlist)
            else:
                nxt = 0

        if not self._load(nxt):
            self._last_action = 'stopped'
            self.is_playing = False
            self.is_paused = False
            return
        self.vlc_player.play()
        QTimer.singleShot(50, self._sync_vlc_volume)
        self.is_playing = True
        self.is_paused = False
        self._last_action = 'playing'
        self._play_started_at = time.time()
        self._record_play_immediate()
        self._transport.set_playing_state(True)
        self._update_now_playing()

    def _prev_track(self):
        """Go back to the previous track."""
        if not self.playlist:
            return
        if self.current_index is not None:
            prev = (self.current_index - 1) % len(self.playlist)
        else:
            prev = 0

        if not self._load(prev):
            self._last_action = 'stopped'
            self.is_playing = False
            self.is_paused = False
            return
        self.vlc_player.play()
        QTimer.singleShot(50, self._sync_vlc_volume)
        self.is_playing = True
        self.is_paused = False
        self._last_action = 'playing'
        self._play_started_at = time.time()
        self._record_play_immediate()
        self._transport.set_playing_state(True)
        self._update_now_playing()

    # ── Scrub / Volume / Speed ───────────────────────────

    def _on_scrub_released(self, pos):
        """Seek to position (0.0–1.0) in the current track."""
        mp = self._vlc_mp()
        length = mp.get_length()
        if length > 0 and (self.is_playing or self.is_paused):
            mp.set_position(pos)

    def _on_volume_changed(self, volume):
        """Apply volume (0–100) to VLC."""
        self._vlc_mp().audio_set_volume(volume)
        if volume > 0:
            self._muted = False
            self._volume_strip.set_mute_icon(False)

    def _toggle_mute(self):
        if self._muted:
            restore_vol = self._pre_mute_vol if self._pre_mute_vol > 0 else 100
            self._volume_strip.set_volume(restore_vol)
            self._vlc_mp().audio_set_volume(restore_vol)
            self._muted = False
            self._volume_strip.set_mute_icon(False)
        else:
            self._pre_mute_vol = self._volume_strip.volume_slider.value()
            self._volume_strip.set_volume(0)
            self._vlc_mp().audio_set_volume(0)
            self._muted = True
            self._volume_strip.set_mute_icon(True)

    def _speed_up(self):
        self._speed = min(round(self._speed + 0.1, 1), 3.0)
        self._apply_speed()

    def _speed_down(self):
        self._speed = max(round(self._speed - 0.1, 1), 0.3)
        self._apply_speed()

    def _speed_reset(self):
        self._speed = 1.0
        self._apply_speed()

    def _apply_speed(self):
        self._vlc_mp().set_rate(self._speed)
        self._transport.set_speed_label(self._speed)

    def _on_auto_reset_speed(self, checked):
        self._auto_reset_speed = checked

    # ── Jump to playing ──────────────────────────────────

    def _jump_to_playing(self):
        """Scroll the track table to the currently playing track."""
        if self.current_index is not None:
            if not self._track_table.jump_to_playlist_index(self.current_index):
                self._offer_clear_filters(self.current_index)

    # ── Slot handlers ────────────────────────────────────

    def _on_play_requested(self, playlist_idx):
        """Handle double-click on a track — play now, queue next, or preview."""
        if self.is_playing and playlist_idx != self.current_index:
            entry = self.playlist[playlist_idx]
            title = entry.get('title', '?')
            choice = self._ask_play_or_queue(title)
            if choice == 'now':
                if self._auto_reset_speed and abs(self._speed - 1.0) > 0.05:
                    self._speed_reset()
                self._play_index(playlist_idx)
            elif choice == 'next':
                self._queue_panel.add_next(playlist_idx)
            elif choice == 'preview':
                self._preview_track(playlist_idx)
            # 'cancel' → do nothing
            return
        # Nothing playing (or same track) — just play immediately
        if self._auto_reset_speed and abs(self._speed - 1.0) > 0.05:
            self._speed_reset()
        self._play_index(playlist_idx)

    def _ask_play_or_queue(self, title):
        """Show Play Now / Play Next / Preview dialog.

        Returns 'now', 'next', 'preview', or 'cancel'.
        Shortcuts: Enter → Play Now, Space → Play Next, P → Preview,
                   Escape → Cancel.
        """
        from PySide6.QtWidgets import QDialog, QDialogButtonBox

        dlg = QDialog(self)
        dlg.setWindowTitle('Play or Queue')
        layout = QVBoxLayout(dlg)
        lbl = QLabel(f'A track is already playing.\n\n"{title}"')
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        btn_box = QDialogButtonBox(dlg)
        btn_now = QPushButton('▶  Play Now')
        btn_next = QPushButton('⏭  Play Next')
        btn_preview = QPushButton('🎧  Preview')
        btn_box.addButton(btn_now, QDialogButtonBox.AcceptRole)
        btn_box.addButton(btn_next, QDialogButtonBox.ActionRole)
        btn_box.addButton(btn_preview, QDialogButtonBox.ActionRole)
        btn_box.addButton(QDialogButtonBox.Cancel)

        # Disable Preview when it isn't actionable (matches context-menu).
        ok, reason = self._preview_available()
        if not ok:
            btn_preview.setEnabled(False)
            btn_preview.setToolTip(reason)

        layout.addWidget(btn_box)

        result = {'choice': 'cancel'}

        def _play_now():
            result['choice'] = 'now'
            dlg.accept()

        def _play_next():
            result['choice'] = 'next'
            dlg.accept()

        def _preview():
            result['choice'] = 'preview'
            dlg.accept()

        btn_now.clicked.connect(_play_now)
        btn_next.clicked.connect(_play_next)
        btn_preview.clicked.connect(_preview)
        btn_box.rejected.connect(dlg.reject)

        # Keyboard shortcuts: Enter → Play Now, Space → Play Next, P → Preview
        QShortcut(QKeySequence(Qt.Key_Return), dlg).activated.connect(_play_now)
        QShortcut(QKeySequence(Qt.Key_Space), dlg).activated.connect(_play_next)
        QShortcut(QKeySequence(Qt.Key_P), dlg).activated.connect(_preview)

        dlg.exec()
        return result['choice']

    def _on_selection_changed(self, indices):
        """Handle track selection change."""
        self._selected_indices = indices

    def _get_selected_indices(self):
        """Return list of currently selected playlist indices."""
        indices = []
        for index in self._track_table.selectionModel().selectedRows():
            from PySide6.QtCore import Qt
            pl_idx = index.data(Qt.UserRole)
            if pl_idx is not None:
                indices.append(pl_idx)
        return indices

    def _on_context_menu(self, playlist_idx, pos):
        """Show context menu on right-click in track table."""
        selected = self._get_selected_indices()
        if not selected:
            selected = [playlist_idx]
        entry = self.playlist[playlist_idx]
        multi = len(selected) > 1
        menu = QMenu(self)
        menu.setToolTipsVisible(True)

        # Play
        if not multi:
            menu.addAction('\u25b6  Play', lambda: self._play_index(playlist_idx))
            preview_act = menu.addAction(
                '\U0001f3a7  Preview',
                lambda: self._preview_track(playlist_idx))
            ok, reason = self._preview_available()
            if not ok:
                preview_act.setEnabled(False)
                preview_act.setToolTip(reason)

        # Add to queue
        q_label = f'\U0001f4cb  Add {len(selected)} to Queue' if multi else '\U0001f4cb  Add to Queue'
        menu.addAction(q_label,
                       lambda idxs=selected: self._queue_panel.add_multiple(idxs))

        menu.addSeparator()

        # Edit actions (single selection only)
        if not multi:
            menu.addAction('\u270f  Edit Title\u2026',
                           lambda: self._ctx_edit_title(playlist_idx))

            # Genre submenu (single)
            genre_sub = menu.addMenu('\U0001f3b5  Genre')
            current_genre = entry.get('genre', 'Unknown')
            for genre in sorted(self.genres):
                lbl = f'\u2713  {genre}' if genre == current_genre else f'     {genre}'
                genre_sub.addAction(
                    lbl, lambda g=genre: self._ctx_set_genre(playlist_idx, g))
            genre_sub.addSeparator()
            genre_sub.addAction('Other\u2026',
                                lambda: self._ctx_edit_genre(playlist_idx))

            menu.addAction('\u270f  Edit Comment\u2026',
                           lambda: self._ctx_edit_comment(playlist_idx))

            # Tags submenu
            if self.config.all_tags:
                tags_sub = menu.addMenu('\U0001f3f7  Tags')
                track_tags = set(entry.get('tags', []))
                for tag in sorted(self.config.all_tags):
                    has = tag in track_tags
                    lbl = f'\u2713  {tag.upper()}' if has else f'     {tag.upper()}'
                    tags_sub.addAction(
                        lbl, lambda t=tag, h=has: self._ctx_toggle_tag(
                            playlist_idx, t, h))
        else:
            # Genre submenu (multi-selection)
            genre_sub = menu.addMenu(f'\U0001f3b5  Set Genre ({len(selected)} tracks)')
            for genre in sorted(self.genres):
                genre_sub.addAction(
                    genre,
                    lambda g=genre, idxs=selected: self._ctx_set_genre_multi(idxs, g))
            genre_sub.addSeparator()
            genre_sub.addAction(
                'Other\u2026',
                lambda idxs=selected: self._ctx_edit_genre_multi(idxs))

        # Hide track
        if not multi:
            hide_label = '👁  Unhide Track' if entry.get('hidden') else '🚫  Hide Track…'
            menu.addAction(hide_label,
                           lambda: self._hide_track(playlist_idx))

        # Playlist submenu
        pl_names = self._sidebar.get_playlist_names()
        if pl_names:
            menu.addSeparator()
            pl_sub = menu.addMenu('\U0001f4c1  Add to Playlist')
            for pl_name in pl_names:
                pl_sub.addAction(
                    pl_name,
                    lambda n=pl_name, idxs=selected: self._ctx_add_to_playlist(
                        n, idxs))

        # Remove from active playlist
        active_pl = self._sidebar.get_active_playlist_name()
        if active_pl:
            n = len(selected)
            lbl = (f'\U0001f5d1  Remove {n} from "{active_pl}"' if multi
                   else f'\U0001f5d1  Remove from "{active_pl}"')
            menu.addAction(
                lbl, lambda idxs=selected: self._ctx_remove_from_playlist(idxs))

        menu.addSeparator()
        n = len(selected)
        r_lbl = f'\U0001f5d1  Remove {n} from Library' if multi else '\U0001f5d1  Remove from Library'
        menu.addAction(r_lbl,
                       lambda idxs=selected: self._ctx_remove_tracks(idxs))

        # menu.exec() blocks until the user picks an item or dismisses —
        # deliberately NOT inside perf.track so we don't measure browse time.
        menu.exec(pos)

    # ── Context menu actions ─────────────────────────────

    def _ctx_edit_title(self, idx):
        entry = self.playlist[idx]
        current = entry.get('title', entry.get('basename', ''))
        new_val, ok = QInputDialog.getText(
            self, 'Edit Title', 'Title:', text=current)
        if ok and new_val.strip():
            entry['title'] = new_val.strip()
            self.db.update_track_field(entry['path'], 'title', new_val.strip())
            self._track_model.update_row(idx)

    def _ctx_set_genre(self, idx, genre):
        entry = self.playlist[idx]
        entry['genre'] = genre
        self.genres.add(genre)
        self.db.update_track_field(entry['path'], 'genre', genre)
        self._track_model.update_row(idx)
        self._sidebar.set_genre_data(self.genres,
                                     self._genre_counts(),
                                     self.config.hidden_genres)

    def _ctx_edit_genre(self, idx):
        entry = self.playlist[idx]
        current = entry.get('genre', 'Unknown')
        new_val, ok = QInputDialog.getText(
            self, 'Change Genre', 'Genre:', text=current)
        if ok and new_val.strip():
            self._ctx_set_genre(idx, new_val.strip())

    def _ctx_set_genre_multi(self, indices, genre):
        """Set genre for multiple tracks at once."""
        self.genres.add(genre)
        for idx in indices:
            entry = self.playlist[idx]
            entry['genre'] = genre
            self.db.update_track_field(entry['path'], 'genre', genre)
            self._track_model.update_row(idx)
        self._sidebar.set_genre_data(self.genres,
                                     self._genre_counts(),
                                     self.config.hidden_genres)

    def _ctx_edit_genre_multi(self, indices):
        """Prompt for a custom genre, then apply to all selected tracks."""
        new_val, ok = QInputDialog.getText(
            self, 'Change Genre', f'Genre for {len(indices)} tracks:')
        if ok and new_val.strip():
            self._ctx_set_genre_multi(indices, new_val.strip())

    def _ctx_edit_comment(self, idx):
        entry = self.playlist[idx]
        current = entry.get('comment', '')
        new_val, ok = QInputDialog.getText(
            self, 'Edit Comment', 'Comment:', text=current)
        if ok:
            entry['comment'] = new_val.strip()
            self.db.update_track_field(entry['path'], 'comment', new_val.strip())
            self._track_model.update_row(idx)

    def _hide_track(self, idx):
        """Hide a track after asking for a reason (stored in comment)."""
        entry = self.playlist[idx]
        title = entry.get('title', '?')
        if entry.get('hidden'):
            # Already hidden — offer to unhide
            entry['hidden'] = False
            self.db.set_track_hidden(entry['path'], False)
            self._apply_filters()
            self.statusBar().showMessage(f'Unhidden: {title}', 3000)
            return
        reason, ok = QInputDialog.getText(
            self, 'Hide Track',
            f'Reason for hiding "{title}":')
        if not ok:
            return
        reason = reason.strip()
        if not reason:
            QMessageBox.warning(self, 'Hide Track',
                                'A reason is required to hide a track.')
            return
        comment = entry.get('comment', '')
        new_comment = f'[HIDDEN] {reason}' if not comment else f'{comment} [HIDDEN] {reason}'
        entry['hidden'] = True
        entry['comment'] = new_comment
        self.db.set_track_hidden(entry['path'], True, new_comment)
        self._apply_filters()
        self._track_model.update_row(idx)
        self.statusBar().showMessage(f'Hidden: {title} — {reason}', 3000)

    def _ctx_toggle_tag(self, idx, tag, currently_has):
        entry = self.playlist[idx]
        if currently_has:
            self.db.remove_tag(entry['path'], tag)
            if tag in entry.get('tags', []):
                entry['tags'].remove(tag)
        else:
            self.db.add_tag(entry['path'], tag)
            entry.setdefault('tags', []).append(tag)
        self._track_model.update_row(idx)

    def _ctx_add_to_playlist(self, pl_name, indices):
        paths = [self.playlist[i]['path'] for i in indices]
        self._sidebar.add_tracks_to_playlist(pl_name, paths)

    def _ctx_remove_from_playlist(self, indices):
        paths = {self.playlist[i]['path'] for i in indices}
        self._sidebar.remove_tracks_from_active_playlist(paths)
        self._update_track_count()

    def _ctx_remove_tracks(self, indices):
        n = len(indices)
        msg = (f'Remove {n} tracks from the library?\n\n(Files will not be deleted.)'
               if n > 1 else
               f'Remove "{self.playlist[indices[0]].get("title", "?")}" from the library?\n\n'
               '(File will not be deleted.)')
        reply = QMessageBox.question(
            self, 'Remove Track', msg,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        # Remove in reverse order to keep indices valid
        for idx in sorted(indices, reverse=True):
            entry = self.playlist[idx]
            path = entry['path']
            if self.current_index == idx:
                self._stop()
                self.current_index = None
            elif self.current_index is not None and self.current_index > idx:
                self.current_index -= 1
            self.db.delete_track(path)
            self.playlist.pop(idx)
            self._path_set.discard(path)
            self._path_to_idx.pop(path, None)
        # Rebuild path→idx mapping
        self._path_to_idx = {e['path']: i for i, e in enumerate(self.playlist)}
        for i, e in enumerate(self.playlist):
            e['_playlist_idx'] = i
        self._apply_filters()

    # ── Voting (from play log) ───────────────────────────

    def _vote_from_log(self, file_path, vote, voter):
        """Record a vote for a track selected in the play log."""
        pl_idx = self._path_to_idx.get(file_path)
        if pl_idx is None:
            return
        entry = self.playlist[pl_idx]

        success, msg = self.db.record_vote(file_path, vote, voter)
        if not success:
            QMessageBox.information(self, 'Already Voted', msg)
            return

        # Update in-memory state
        entry['rating'] = entry.get('rating', 0) + vote
        if voter:
            self.all_voters.add(voter)
            if vote > 0:
                entry.setdefault('liked_by', set()).add(voter)
            else:
                entry.setdefault('disliked_by', set()).add(voter)

        # Recalculate score
        import math
        likes = len(entry.get('liked_by', set()))
        dislikes = len(entry.get('disliked_by', set()))
        plays = entry.get('play_count', 0)
        prior = 1
        smoothed = (likes + prior) / (likes + dislikes + 2 * prior)
        engagement = math.log(plays + 1, 10) / math.log(101, 10)
        score = smoothed * (0.5 + 0.5 * engagement)
        if entry.get('hidden'):
            score = 0.0
        entry['likes'] = likes
        entry['dislikes'] = dislikes
        entry['score'] = round(score * 100)

        self._track_model.update_row(pl_idx)
        self._play_log.set_voters(self.all_voters)
        self._search_bar.set_voters(self.all_voters)

    # ── Equalizer ────────────────────────────────────────

    def _show_eq_dialog(self):
        """Open the per-track equalizer dialog."""
        path = None
        title = None
        if self.current_index is not None:
            entry = self.playlist[self.current_index]
            path = entry.get('path')
            title = entry.get('title', entry.get('basename', ''))
        dlg = EqualizerDialog(
            self, db=self.db, vlc_player=self.vlc_player,
            track_path=path, track_title=title)
        dlg.exec()
        self._update_eq_button()

    def _apply_eq_for_current(self):
        """Load and apply saved EQ for the current track."""
        path = None
        if self.current_index is not None:
            path = self.playlist[self.current_index].get('path')
        has_eq = apply_eq_for_track(self.db, self.vlc_player, path)
        self._update_eq_button(has_eq)

    def _update_eq_button(self, has_eq=None):
        """Style the EQ button green when a custom EQ is active."""
        if has_eq is None:
            # Check DB
            if self.current_index is not None:
                path = self.playlist[self.current_index].get('path')
                tid = self.db.get_track_id(path) if path else None
                row = self.db.load_track_eq(tid) if tid else None
                has_eq = row is not None
            else:
                has_eq = False
        if has_eq:
            self._btn_eq.setIcon(self._icon_eq_on)
            self._btn_eq.setStyleSheet(
                'QPushButton { background-color: #1a3d1a;'
                '  border: 1px solid #4caf50; border-radius: 4px;'
                '  min-height: 0px; padding: 0px; }'
                'QPushButton:hover { background-color: #2a5a2a; }')
        else:
            self._btn_eq.setIcon(self._icon_eq_off)
            self._btn_eq.setStyleSheet('min-height: 0px; padding: 0px;')

    # ── Settings ─────────────────────────────────────────

    @perf.track
    def _open_settings(self, tab=None):
        """Open the settings dialog and apply changes on save."""
        dlg = SettingsDialog(
            self, config=self.config, db=self.db, genres=self.genres,
            volume_strip=self._volume_strip)
        if tab:
            dlg.show_tab(tab)
        if dlg.exec():
            # Refresh UI elements that depend on config
            self._sidebar.set_genre_data(
                sorted(self.genres),
                self._genre_counts(),
                self.config.hidden_genres)
            self._tag_bar.set_tags(self.config.all_tags, self.config.tag_rows)
            if self.config.length_filter_durations:
                opts = [label for label, lo, hi in self.config.length_filter_durations]
                self._search_bar.set_length_options(opts)
            # Apply saved fade settings
            self._volume_strip.apply_config(self.config)
            self._volume_panel.pull_fader.apply_config(self.config)

    # ── Misc dialogs ────────────────────────────────────

    def _random_queue_dialog(self):
        """Open the random queue generator and apply result to queue panel."""
        dlg = RandomQueueDialog(
            self, playlist=self.playlist, genres=self.genres,
            all_tags=self.config.all_tags)
        if dlg.exec() and dlg.result_indices:
            self._queue_panel.set_queue(dlg.result_indices)

    def _show_audit_log(self):
        """Show the audit log viewer."""
        AuditLogDialog(self, db=self.db).exec()

    def _scan_missing_files(self):
        """Scan all tracks for missing files on disk (background thread)."""
        if hasattr(self, '_missing_scan_worker') and self._missing_scan_worker is not None:
            self._debug_log('WARN', 'Missing-file scan already in progress')
            return

        tracks = [(e['path'], e.get('_abs_path', ''))
                   for e in self.playlist]
        if not tracks:
            self._debug_log('INFO', 'No tracks to scan')
            return

        # Prepare output file
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        self._missing_scan_log_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), '..',
            f'missing_files_{stamp}.log')
        self._missing_scan_results = []

        # Show progress bar
        self._scan_progress.setMaximum(len(tracks))
        self._scan_progress.setValue(0)
        self._scan_progress.setFormat('Scanning… %v / %m')
        self._scan_progress.show()

        self._debug_log('INFO',
            f'Starting missing-file scan: {len(tracks)} tracks')

        worker = _MissingFileScanWorker(tracks, self)
        self._missing_scan_worker = worker

        worker.progress.connect(self._on_missing_scan_progress)
        worker.missing_found.connect(self._on_missing_file_found)
        worker.finished_ok.connect(self._on_missing_scan_finished)
        worker.start()

    def _on_missing_scan_progress(self, current, total):
        self._scan_progress.setValue(current)

    def _on_missing_file_found(self, rel_path, abs_path):
        self._debug_log('WARN', f'MISSING: {abs_path}')
        self._missing_scan_results.append(abs_path)

        # Hide the missing track in DB and in-memory
        pl_idx = self._path_to_idx.get(rel_path)
        if pl_idx is not None:
            entry = self.playlist[pl_idx]
            if not entry.get('hidden'):
                comment = entry.get('comment', '')
                new_comment = (f'[HIDDEN] MISSING' if not comment
                               else f'{comment} [HIDDEN] MISSING')
                entry['hidden'] = True
                entry['comment'] = new_comment
                entry['score'] = 0
                self.db.set_track_hidden(rel_path, True, new_comment)

    def _on_missing_scan_finished(self, total_scanned, missing_count):
        self._scan_progress.hide()
        self._missing_scan_worker = None

        # Write results to file
        log_path = self._missing_scan_log_path
        try:
            with open(log_path, 'w', encoding='utf-8') as f:
                f.write(f'Missing file scan — {datetime.now().isoformat()}\n')
                f.write(f'Scanned: {total_scanned}  Missing: {missing_count}\n')
                f.write('-' * 60 + '\n')
                for p in self._missing_scan_results:
                    f.write(p + '\n')
        except Exception as e:
            self._debug_log('ERROR', f'Failed to write scan log: {e}')

        if missing_count == 0:
            self._debug_log('INFO',
                f'Scan complete: all {total_scanned} files present')
            self.statusBar().showMessage(
                f'Scan complete — all {total_scanned} files OK', 5000)
        else:
            self._debug_log('WARN',
                f'Scan complete: {missing_count} of {total_scanned} '
                f'files missing — see {os.path.basename(log_path)}')
            self.statusBar().showMessage(
                f'{missing_count} missing file(s) hidden — see debug log',
                8000)
            self._apply_filters()

    def _unhide_present_files(self):
        """Scan all hidden tracks; unhide any whose file is on disk.

        Counterpart to 'Scan for Missing Files' — that tool hides
        tracks whose files have vanished, this one undoes the hide
        when the file has come back (e.g. external drive reconnected
        or library moved).
        """
        # Query the DB directly so we catch hidden rows even if they
        # were filtered out of self.playlist for some reason.
        con = self.db.connect()
        cur = con.execute(
            "SELECT file_path, title, comment FROM tracks WHERE hidden = 1"
        )
        rows = cur.fetchall()
        con.close()

        if not rows:
            QMessageBox.information(
                self, 'Unhide Tracks',
                'No hidden tracks in the database.')
            return

        # Confirm before doing anything destructive-ish.
        reply = QMessageBox.question(
            self, 'Unhide Tracks Present on Disk',
            f'Scan {len(rows)} hidden track(s) and unhide any whose '
            f'file currently exists on disk?\n\n'
            f'The "[HIDDEN] ..." marker will be stripped from the comment.',
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        unhidden = 0
        still_missing = 0
        for rel_path, title, comment in rows:
            abs_path = self._abs_path(rel_path)
            if not os.path.isfile(abs_path):
                still_missing += 1
                continue

            # Strip any "[HIDDEN] ..." trailers we appended at hide time.
            new_comment = comment or ''
            marker = '[HIDDEN]'
            if marker in new_comment:
                new_comment = new_comment.split(marker, 1)[0].rstrip(' ')

            self.db.set_track_hidden(rel_path, False, new_comment)

            # Sync the in-memory playlist entry too, if present, so
            # the user doesn't need to reload to see the change.
            pl_idx = self._path_to_idx.get(rel_path)
            if pl_idx is not None:
                entry = self.playlist[pl_idx]
                entry['hidden'] = False
                entry['comment'] = new_comment
                try:
                    self._track_model.update_row(pl_idx)
                except Exception:
                    pass

            unhidden += 1
            self._debug_log('INFO', f'Unhidden (file present): {title or rel_path}')

        if unhidden:
            self._apply_filters()

        QMessageBox.information(
            self, 'Unhide Tracks',
            f'Unhidden: {unhidden}\n'
            f'Still missing on disk (left hidden): {still_missing}',
        )
        self.statusBar().showMessage(
            f'Unhide scan complete — {unhidden} unhidden, '
            f'{still_missing} still missing', 6000)

    def _on_play_from_queue(self, playlist_idx):
        """Handle double-click on a queue item — play immediately."""
        if self._auto_reset_speed and abs(self._speed - 1.0) > 0.05:
            self._speed_reset()
        self._play_index(playlist_idx)

    def _jump_to_track_index(self, playlist_idx):
        """Scroll and select a track in the main table by playlist index."""
        if not self._track_table.jump_to_playlist_index(playlist_idx):
            self._offer_clear_filters(playlist_idx)

    def _offer_clear_filters(self, playlist_idx):
        """Show a dialog when a track is hidden by filters."""
        entry = self.playlist[playlist_idx] if playlist_idx < len(self.playlist) else None
        title = entry.get('title', '') if entry else ''
        msg = f'"{title}" is hidden by the current filters.'
        reply = QMessageBox.question(
            self, 'Track Not Visible',
            f'{msg}\n\nClear all filters to show it?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply == QMessageBox.Yes:
            self._search_bar._reset_all()               # resets combos + emits filters_reset
            self._tag_bar._on_all_clicked()              # deselect all tag buttons
            self._sidebar._genre_list.setCurrentRow(0)   # select "All" genre
            self._sidebar._playlist_list.setCurrentRow(0)  # select "All Tracks"
            self._track_table.jump_to_playlist_index(playlist_idx)

    # ── Poll timer ───────────────────────────────────────

    def _poll(self):
        """Periodic update: scrub position, time labels, auto-advance."""
        try:
            self._poll_inner()
        except Exception:
            pass  # swallow errors in the poll loop

    @perf.track(quiet=True)
    def _poll_inner(self):
        mp = self._vlc_mp()
        is_playing = mp.is_playing()

        # Reset consecutive skip counter when a track is genuinely playing
        if is_playing and self._consecutive_skips > 0:
            self._consecutive_skips = 0

        # Pulse the active-output LED only while audio is actually flowing.
        ind = getattr(self, '_active_output_indicator', None)
        if ind is not None:
            ind.set_playing(bool(is_playing))

        # Update scrub slider and time labels
        scrubbing = self._transport.is_user_scrubbing or self._wf_user_scrubbing
        if not scrubbing:
            length = mp.get_length()
            pos = mp.get_position()
            if length > 0 and pos >= 0:
                self._transport.set_scrub_position(pos)
                self._waveform_bar.set_position(pos)
                self._transport.set_time_labels(int(pos * length), length)
            elif not is_playing and not self.is_paused:
                self._transport.set_scrub_position(0)
                self._waveform_bar.set_position(0)
                self._transport.set_time_labels(0, 0)

        # Auto-advance: VLC finished playing and we were in 'playing' state.
        # Behaviour: only follow the play queue. If the queue is empty, stop.
        if not is_playing and self._last_action == 'playing' and not self.is_paused:
            # Guard: don't auto-advance within 1.5s of play (VLC async startup)
            if time.time() - self._play_started_at < 1.5:
                return
            if self._consecutive_skips >= 3:
                self._consecutive_skips = 0
                self._stop()
            elif self._queue_panel._queue:
                # Queue has items — advance via _next_track (queue-aware)
                self._consecutive_skips += 1
                self._next_track()
            else:
                # No queue → stop instead of auto-playing the next library track
                self._consecutive_skips = 0
                self._stop()

    # ── Keyboard shortcuts ─────────────────────────────

    def _bind_shortcuts(self):
        """Set up global keyboard shortcuts."""
        def _sc(key, slot):
            s = QShortcut(QKeySequence(key), self)
            s.activated.connect(slot)
            return s

        _sc('Space',      self._play_pause)
        _sc('Right',      self._next_track)
        _sc('Left',       self._prev_track)
        _sc('Escape',     self._stop)
        _sc('Ctrl+F',     self._focus_search)
        _sc('F1',         self._toggle_sidebar)
        _sc('F2',         self._toggle_right_panel)
        _sc('F3',         self._toggle_tag_bar)
        _sc('F4',         self._toggle_search_bar)
        _sc('Ctrl+L',     self._toggle_lite_mode)
        _sc('F10',        self._toggle_debug_panel)
        _sc('F11',        self._toggle_fullscreen)
        _sc('P',          self._preview_selected)

    def _focus_search(self):
        """Focus the search box."""
        self._search_bar.focus_search()

    def _toggle_sidebar(self):
        """Show/hide the left sidebar panel."""
        if self._sidebar.isVisible():
            self._sidebar.hide()
        else:
            self._sidebar.show()

    def _toggle_right_panel(self):
        """Show/hide the right queue/play-log panel."""
        if self._right_splitter.isVisible():
            self._right_splitter.hide()
        else:
            self._right_splitter.show()

    def _toggle_tag_bar(self):
        """Show/hide the tag filter bar."""
        if self._tag_bar.isVisible():
            self._tag_bar.hide()
        else:
            self._tag_bar.show()

    def _toggle_search_bar(self):
        """Show/hide the search/filter bar."""
        if self._search_bar.isVisible():
            self._search_bar.hide()
        else:
            self._search_bar.show()

    def _toggle_show_hidden_genres(self, checked):
        """Toggle visibility of hidden genres in the sidebar genre list."""
        self._sidebar.set_show_hidden(checked)
        self._sidebar.set_genre_data(self.genres,
                                     self._genre_counts(),
                                     self.config.hidden_genres)

    def _toggle_show_hidden_tracks(self, checked):
        """Toggle visibility of hidden tracks in the track listing."""
        self._show_hidden_tracks = checked
        self._apply_filters()

    def _toggle_lite_mode(self):
        """Toggle lite mode — hides sidebar, search bar, and tag bar."""
        self._lite_mode = not self._lite_mode
        if self._lite_mode:
            self._sidebar.hide()
            self._search_bar.hide()
            self._tag_bar.hide()
        else:
            self._sidebar.show()
            self._search_bar.show()
            self._tag_bar.show()

    def _toggle_fullscreen(self):
        """Toggle between fullscreen and normal window."""
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _toggle_debug_panel(self):
        """Show/hide the debug log panel."""
        if self._debug_panel.isVisible():
            self._debug_panel.hide()
        else:
            self._debug_panel.show()

    def _toggle_waveform_scrub(self, checked):
        """Switch between waveform moodbar and plain slider.

        Intentionally not persisted — every session starts with the
        normal scrub bar regardless of the previous session's choice.
        """
        self.config.waveform_enabled = checked
        if checked:
            self._waveform_bar.show()
            self._waveform_legend.show()
            if self.current_index is not None:
                self._start_waveform(self.current_index)
        else:
            self._waveform_bar.hide()
            self._waveform_legend.hide()
            self._waveform_bar.clear()
            self._waveform_settings_panel.hide()
            self._cancel_waveform()
        self.statusBar().showMessage(
            'Waveform scrub bar ' + ('enabled' if checked else 'disabled'), 3000)

    def _toggle_waveform_settings(self):
        """Show/hide the waveform settings panel."""
        if self._waveform_settings_panel.isVisible():
            self._waveform_settings_panel.hide()
        else:
            self._waveform_settings_panel.show()

    def _on_wf_scrub_pressed(self):
        """Standalone waveform bar: user started scrubbing."""
        self._wf_user_scrubbing = True

    def _on_wf_scrub_moved(self, pos):
        """Standalone waveform bar: user is dragging."""
        # Also update transport's time display
        mp = self._vlc_mp()
        length = mp.get_length()
        if length > 0:
            self._transport.set_time_labels(int(pos * length), length)

    def _on_wf_scrub_released(self, pos):
        """Standalone waveform bar: user finished scrubbing — seek."""
        self._wf_user_scrubbing = False
        mp = self._vlc_mp()
        length = mp.get_length()
        if length > 0 and (self.is_playing or self.is_paused):
            mp.set_position(pos)

    def _on_wf_visual_changed(self):
        """Waveform settings changed — rebin and repaint (no regeneration)."""
        self._waveform_bar._rebin()
        self._waveform_bar.update()

    def _on_wf_analysis_changed(self):
        """Waveform analysis settings changed — regenerate current track."""
        self._waveform_legend.update()  # refresh frequency labels
        if self.config.waveform_enabled and self.current_index is not None:
            # Clear cache for this track and regenerate
            entry = self.playlist[self.current_index]
            rel_path = entry.get('path', '')
            try:
                self.db.save_waveform(rel_path, None)
            except Exception:
                pass
            self._start_waveform(self.current_index)

    def _reset_track_list_default(self):
        """Reset columns to the default visible set and widths."""
        self._track_table.set_visible_columns(list(DEFAULT_VISIBLE_COLUMNS))
        for col, width in self._track_table._default_widths.items():
            self._track_table.setColumnWidth(col, width)
        self.statusBar().showMessage('Track list reset to default layout', 3000)

    def _show_all_columns(self):
        """Make all columns visible."""
        self._track_table.set_visible_columns(list(ALL_COLUMNS))
        self.statusBar().showMessage('All columns visible', 3000)

    def _reset_column_widths(self):
        """Ensure key columns are wide enough to show their values."""
        table = self._track_table
        key_cols = {4: 'Length', 5: 'Score', 6: 'Rating', 11: 'Plays', 13: 'Last Played'}
        changed = False
        for col, label in key_cols.items():
            if table.isColumnHidden(col):
                continue
            min_w = table._default_widths.get(col, 60)
            if table.columnWidth(col) < min_w:
                table.setColumnWidth(col, min_w)
                changed = True
        if changed:
            table._rebalance_columns()
            self.statusBar().showMessage('Column widths adjusted', 3000)
        else:
            self.statusBar().showMessage('Columns already wide enough', 3000)

    def _debug_log(self, level, msg):
        """Write a message to the debug panel."""
        self._debug_panel.log(level, msg)

    # ── Audio device routing ─────────────────────────────

    def _refresh_audio_device_menus(self):
        """(Re)populate the Audio → Main Output / Preview Output sub-menus.

        Driven entirely by OutputManager state.  Absent devices are still
        listed so the user can see what was previously selected, but they
        are disabled and labelled "(not present)".
        """
        devices = self._output_mgr.devices()

        for sub, current_id, setter in [
            (self._audio_main_sub, self.config.main_audio_device,
             self._set_main_audio_device),
            (self._audio_preview_sub, self.config.preview_audio_device,
             self._set_preview_audio_device),
        ]:
            sub.clear()
            for dev in devices:
                prefix = '\u2713  ' if dev.device_id == current_id else '     '
                action = sub.addAction(
                    f'{prefix}{dev.label()}',
                    lambda d=dev.device_id, s=setter: s(d),
                )
                action.setData(dev.device_id)
                if not dev.is_usable():
                    action.setEnabled(False)

        # Refresh the active-output indicator's per-segment usability.
        self._refresh_active_output_indicator()

    def _resolve_output_device(self, which: str):
        """Resolve the device for one side of the segmented toggle.

        Returns an ``AudioDevice`` if usable, else ``None``.  Honours
        OutputManager.resolve()'s strict semantics — an absent or
        unconfigured device returns ``None``.
        """
        if which == 'speaker':
            return self._output_mgr.resolve(
                self.config.main_audio_device,
                getattr(self.config, 'main_audio_device_description', ''),
            )
        if which == 'headphones':
            return self._output_mgr.resolve(
                self.config.preview_audio_device,
                getattr(self.config, 'preview_audio_device_description', ''),
            )
        return None

    def _refresh_active_output_indicator(self):
        """Grey out segments whose device is unconfigured or absent."""
        ind = getattr(self, '_active_output_indicator', None)
        if ind is None:
            return
        for which, friendly in (
            ('speaker', 'Speaker'), ('headphones', 'Headphones'),
        ):
            dev = self._resolve_output_device(which)
            usable = dev is not None
            tooltip = ''
            if not usable:
                pretty = 'main output' if which == 'speaker' else 'preview output'
                tooltip = (
                    f'No {pretty} configured or device unavailable.\n'
                    f'Configure via Audio menu.'
                )
            ind.set_segment_usable(which, usable, tooltip)

    def _on_active_output_changed(self, which: str):
        """Handle a click on the active-output indicator.

        On backends where the router can move a *live* stream
        reliably (Linux/pulse via ``pactl move-sink-input``) we do an
        instant in-place move — no media reload, no seek, ~50 ms gap.

        On backends where live-move is unreliable (Windows mmdevice —
        ``audio_output_device_set`` is honoured only on the *next*
        play(), not on the in-flight stream) we instead **stop**
        playback.  The next time the user hits play, the new device
        will be picked up cleanly.  This trades a small amount of
        convenience for predictable behaviour — the alternative is
        the stream silently keeping the old output, which is what
        prompted this change.
        """
        if which == self.config.active_output:
            return
        target = self._resolve_output_device(which)
        if target is None:
            self._debug_log(
                'WARN',
                f'Cannot switch active output to {which}: device unavailable',
            )
            self.statusBar().showMessage(
                f'Cannot switch to {which}: device unavailable', 4000)
            self._refresh_active_output_indicator()
            return

        self.config.active_output = which
        target_id = target.device_id or ''
        was_playing = bool(self.is_playing or self.is_paused)

        if self._router.supports_live_move:
            self._router.move_player(self._vlc_mp(), target_id)
            self._debug_log(
                'INFO',
                f'Active output -> {which} '
                f'({target.description or target.device_id})',
            )
        else:
            # Pre-pin so the *next* play() lands on the new device,
            # then stop any in-flight stream — switching mid-track is
            # unreliable on this backend.
            self._router.pin_player(self._vlc_mp(), target_id)
            if was_playing:
                self._stop()
                self.statusBar().showMessage(
                    f'Output changed to {which} — playback stopped. '
                    f'Press play to resume.', 5000)
                self._debug_log(
                    'INFO',
                    f'Active output -> {which} '
                    f'({target.description or target.device_id}); '
                    f'playback stopped (live-move unsupported on this backend)',
                )
            else:
                self._debug_log(
                    'INFO',
                    f'Active output -> {which} '
                    f'({target.description or target.device_id})',
                )

        self._active_output_indicator.set_output(which)

    def _set_main_audio_device(self, device_id):
        """Persist the new Main Output choice and re-route the main
        player to it (only if the user is currently on 'speaker' —
        otherwise the change takes effect next time they switch back).

        On backends without reliable live-move (Windows mmdevice) we
        stop in-flight playback rather than attempt a mid-stream
        re-pin; the new device will be honoured on the next play().
        """
        old_id = self.config.main_audio_device
        self.config.main_audio_device = device_id
        dev = self._output_mgr.find_by_id(device_id)
        self.config.main_audio_device_description = dev.description if dev else ''
        if (old_id != device_id
                and self.config.active_output == 'speaker'):
            self._router.pin_player(self._vlc_mp(), device_id or '')
            if (not self._router.supports_live_move
                    and (self.is_playing or self.is_paused)):
                self._stop()
                self.statusBar().showMessage(
                    'Main output device changed — playback stopped. '
                    'Press play to resume.', 5000)
        self._refresh_audio_device_menus()
        self.config.save()
        label = dev.description if dev else (device_id or 'System Default')
        self._debug_log('INFO', f'Main audio output -> {label}')

    def _set_preview_audio_device(self, device_id):
        """Persist the new Preview Output choice.  If main playback is
        currently routed via the headphones segment of the indicator,
        re-pin to the new sink immediately (or stop, on backends
        without reliable live-move).  The preview dock (when open)
        will pick up the new sink on next play.
        """
        old_id = self.config.preview_audio_device
        self.config.preview_audio_device = device_id
        dev = self._output_mgr.find_by_id(device_id)
        self.config.preview_audio_device_description = dev.description if dev else ''
        if (old_id != device_id
                and self.config.active_output == 'headphones'):
            self._router.pin_player(self._vlc_mp(), device_id or '')
            if (not self._router.supports_live_move
                    and (self.is_playing or self.is_paused)):
                self._stop()
                self.statusBar().showMessage(
                    'Preview output device changed — playback stopped. '
                    'Press play to resume.', 5000)
        self._refresh_audio_device_menus()
        self.config.save()
        label = dev.description if dev else (device_id or 'System Default')
        self._debug_log('INFO', f'Preview audio output -> {label}')

    def _apply_main_audio_device(self):
        """Startup hook: log whether the configured device is present.

        Actual routing happens via the AudioRouter's
        MediaPlayerPlaying event hook (set up in __init__) the first
        time playback starts, so there's nothing to push to libvlc here.
        """
        configured_id = self.config.main_audio_device
        configured_desc = getattr(self.config, 'main_audio_device_description', '')
        device = self._output_mgr.resolve(configured_id, configured_desc)
        if device is None:
            self._debug_log(
                'WARN',
                'Configured main audio device unavailable - '
                'falling back to system default sink',
            )
            return
        self._debug_log(
            'INFO',
            f'Main audio device configured: {device.description!r} '
            f'(sink: {device.device_id!r})',
        )

    def _on_device_disappeared(self, device_id, description):
        """React to hot-plug removal of an audio device."""
        # If the missing device was the one driving main playback, warn loudly.
        if device_id == self.config.main_audio_device:
            self._debug_log(
                'WARN',
                f'Main output device disappeared: {description or device_id}',
            )
            self.statusBar().showMessage(
                f'Audio device unplugged: {description or device_id}', 5000)
        if device_id == self.config.preview_audio_device:
            self._debug_log(
                'WARN',
                f'Preview output device disappeared: {description or device_id}',
            )

    def _on_device_appeared(self, device_id, description):
        """React to hot-plug arrival of an audio device."""
        # If a previously-configured device just reappeared, re-apply it.
        if device_id == self.config.main_audio_device:
            self._debug_log(
                'INFO',
                f'Configured main device reappeared — re-applying: {description}',
            )
            self._apply_main_audio_device()

    # ── Debug menu actions ───────────────────────────────

    def _debug_force_scan_devices(self):
        self._output_mgr.scan(reason='debug-menu-force-scan')
        self.statusBar().showMessage('Audio devices rescanned', 2000)

    def _debug_show_device_dialog(self):
        if self._device_debug_dialog is None or not self._device_debug_dialog.isVisible():
            self._device_debug_dialog = AudioDeviceDebugDialog(
                self._output_mgr, parent=self,
            )
        self._device_debug_dialog.show()
        self._device_debug_dialog.raise_()
        self._device_debug_dialog.activateWindow()

    def _debug_clear_device_overrides(self):
        self._output_mgr.debug_clear_overrides()
        self.statusBar().showMessage('Forced-absent overrides cleared', 2000)

    def _debug_beep_all_devices(self):
        """Play a 880 Hz beep through every present device, staggered by
        ~600 ms so you can identify which physical output is which."""
        present = [d for d in self._output_mgr.devices() if d.is_usable()]
        for i, dev in enumerate(present):
            QTimer.singleShot(
                i * 600,
                lambda d=dev: self._output_mgr.play_test_beep(d))
        self.statusBar().showMessage(
            f'Beeping {len(present)} audio device(s)...', 3000)

    # ── Preview ──────────────────────────────────────────

    def _preview_available(self):
        """Why (or whether) the Preview action is available right now.

        Returns ``(ok, reason)`` where ``reason`` is empty when ok and
        otherwise a short user-facing explanation suitable for tooltips
        and status-bar warnings.
        """
        if self.config.active_output == 'headphones':
            return (False,
                    'Preview is only available when Speaker is the active '
                    'output (preview always plays on Headphones).')
        if self._resolve_output_device('headphones') is None:
            return (False,
                    'No Headphones output configured or device unavailable. '
                    'Configure via Audio menu.')
        return (True, '')

    def _preview_track(self, playlist_idx):
        """Open (or replace) the headphones preview dock for a track."""
        ok, reason = self._preview_available()
        if not ok:
            self.statusBar().showMessage(reason, 4000)
            self._debug_log('INFO', f'Preview blocked: {reason}')
            return

        self._close_preview()

        headphones = self._resolve_output_device('headphones')
        if headphones is None:
            # Lost between the check and now (hot-unplug); abort silently.
            self.statusBar().showMessage(
                'Headphones device went away — preview cancelled.', 4000)
            return

        entry = self.playlist[playlist_idx]

        # Try to pass cached waveform data through.
        wf_data = None
        rel_path = entry.get('path', '')
        cached = self.db.get_waveform(rel_path)
        if cached:
            try:
                wf_data = deserialise_waveform(cached)
            except Exception:
                pass

        dock = PreviewDock(
            track_entry=entry,
            output_mgr=self._output_mgr,
            headphones_device=headphones,
            router=self._router,
            waveform_data=wf_data,
            parent=self,
        )
        # Default to floating so it doesn't shove the rest of the UI around;
        # user can dock it into any side via drag.
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        dock.setFloating(True)

        # Wire the three action triggers to the existing main-transport /
        # queue routes, scoped to *this* track.
        dock.play_now_requested.connect(
            lambda idx=playlist_idx: self._play_index(idx))
        dock.play_next_requested.connect(
            lambda idx=playlist_idx: self._queue_panel.add_next(idx))
        dock.add_to_queue_requested.connect(
            lambda idx=playlist_idx: self._queue_panel.add(idx))

        dock.closed.connect(self._on_preview_closed)
        self._preview_dialog = dock
        dock.show()
        self._debug_log('INFO',
                        f'Preview: {entry.get("title", entry.get("basename", "?"))}')

    def _preview_selected(self):
        """Preview the first selected track (P shortcut)."""
        ok, reason = self._preview_available()
        if not ok:
            self.statusBar().showMessage(reason, 4000)
            return
        selected = self._get_selected_indices()
        if selected:
            self._preview_track(selected[0])

    def _close_preview(self):
        """Stop and close the preview dialog if it is open."""
        if self._preview_dialog is not None:
            try:
                self._preview_dialog.stop_and_release()
                self._preview_dialog.close()
            except RuntimeError:
                pass  # already deleted
            self._preview_dialog = None

    def _on_preview_closed(self):
        """Slot for PreviewDialog.closed signal."""
        self._preview_dialog = None

    # ── Waveform ─────────────────────────────────────────

    @perf.track
    def _start_waveform(self, playlist_idx):
        """Kick off waveform generation for the given track.

        Checks the DB cache first; spawns a background worker on miss.
        Cancels any in-flight worker.  Skipped when waveform is disabled.
        """
        if not self.config.waveform_enabled:
            return

        # Cancel previous worker
        if self._waveform_worker is not None:
            self._waveform_worker.cancel()
            self._waveform_worker = None

        entry = self.playlist[playlist_idx]
        abs_path = entry.get('_abs_path', '')
        rel_path = entry.get('path', '')

        # Try cache
        cached = self.db.get_waveform(rel_path)
        if cached:
            try:
                data = deserialise_waveform(cached)
                self._waveform_bar.set_waveform(data)
                return
            except Exception:
                pass  # corrupt cache — regenerate

        # Show loading state
        self._waveform_bar.set_loading(True)
        self._debug_log('INFO', f'Waveform: generating for {os.path.basename(abs_path)}')

        # Spawn worker
        worker = WaveformWorker(abs_path, parent=self)
        worker.finished.connect(
            lambda fp, data, rp=rel_path: self._on_waveform_ready(rp, fp, data))
        self._waveform_worker = worker
        worker.start()

    @perf.track
    def _on_waveform_ready(self, rel_path, file_path, data):
        """Slot: background waveform generation finished."""
        self._waveform_worker = None
        if not data:
            self._waveform_bar.set_loading(False)
            self._debug_log('WARN', f'Waveform generation failed for {os.path.basename(file_path)}')
            return

        self._debug_log('INFO', f'Waveform: ready ({len(data)} bins) for {os.path.basename(file_path)}')

        # Cache to DB
        try:
            blob = serialise_waveform(data)
            self.db.save_waveform(rel_path, blob)
        except Exception as e:
            self._debug_log('WARN', f'Waveform cache save failed: {e}')

        # Apply to scrub bar (only if we're still on the same track)
        if self.current_index is not None:
            cur_path = self.playlist[self.current_index].get('_abs_path', '')
            if cur_path == file_path:
                self._waveform_bar.set_waveform(data)

    def _cancel_waveform(self):
        """Cancel any in-flight waveform worker."""
        if self._waveform_worker is not None:
            self._waveform_worker.cancel()
            self._waveform_worker = None

    # ── Drag-and-drop ─────────────────────────────────

    _AUDIO_EXTS = ('.mp3', '.wav', '.ogg', '.flac')

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def _is_inside_library(self, path):
        root = self.config.library_root
        if not root:
            return True
        try:
            ap = os.path.normcase(os.path.abspath(path))
            rp = os.path.normcase(os.path.abspath(root))
            return os.path.commonpath([ap, rp]) == rp
        except ValueError:
            return False

    def _ask_drop_mode(self, count):
        """Ask how to handle dropped files outside the library.
        Returns 'copy', 'move', 'link' or None (cancel)."""
        remembered = getattr(self, '_drop_mode', None)
        if remembered:
            return remembered
        box = QMessageBox(self)
        box.setWindowTitle('Add to library')
        box.setText(f'{count} file(s) are outside the library folder.')
        box.setInformativeText(
            'Copy or move them into the library (under "Incoming"), '
            'or add them where they are.\n'
            'Move removes the originals.')
        b_copy = box.addButton('Copy into library', QMessageBox.AcceptRole)
        b_move = box.addButton('Move into library', QMessageBox.DestructiveRole)
        b_link = box.addButton('Add in place', QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        cb = QCheckBox('Remember my choice this session')
        box.setCheckBox(cb)
        box.exec()
        clicked = box.clickedButton()
        mode = {b_copy: 'copy', b_move: 'move', b_link: 'link'}.get(clicked)
        if mode and cb.isChecked():
            self._drop_mode = mode
        return mode

    @staticmethod
    def _unique_dest(dest):
        if not os.path.exists(dest):
            return dest
        base, ext = os.path.splitext(dest)
        n = 1
        while os.path.exists(f'{base} ({n}){ext}'):
            n += 1
        return f'{base} ({n}){ext}'

    @perf.track
    def dropEvent(self, event):
        """Handle files/folders dropped from a file manager."""
        urls = event.mimeData().urls()
        event.acceptProposedAction()
        if not urls:
            return
        # (source_abs_path, relative subpath under Incoming/)
        items = []
        for url in urls:
            path = url.toLocalFile()
            if not path:
                continue
            if os.path.isdir(path):
                top = os.path.basename(os.path.normpath(path))
                for root_dir, _, filenames in os.walk(path):
                    for name in filenames:
                        if name.lower().endswith(self._AUDIO_EXTS):
                            full = os.path.join(root_dir, name)
                            items.append(
                                (full, os.path.join(
                                    top, os.path.relpath(full, path))))
            elif os.path.isfile(path) and path.lower().endswith(self._AUDIO_EXTS):
                items.append((path, os.path.basename(path)))
        if not items:
            return

        lib = self.config.library_root
        outside = [it for it in items if not self._is_inside_library(it[0])]
        mode = 'link'
        if lib and os.path.isdir(lib) and outside:
            mode = self._ask_drop_mode(len(outside))
            if mode is None:
                return

        to_add = []
        failed = 0
        for src, sub in items:
            if mode == 'link' or self._is_inside_library(src):
                to_add.append(src)
                continue
            dest = self._unique_dest(os.path.join(lib, 'Incoming', sub))
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if mode == 'copy':
                    shutil.copy2(src, dest)
                else:
                    shutil.move(src, dest)
                to_add.append(dest)
            except OSError as e:
                failed += 1
                self._debug_log('ERROR', f'Drop {mode} failed for {src}: {e}')

        new_entries = (self._add_paths_with_progress(to_add, f'Drop ({mode})')
                       if to_add else [])
        self._refresh_after_add(new_entries)
        msg = f'Dropped {len(new_entries)} track(s)'
        if failed:
            msg += f' ({failed} failed, see debug log)'
        self._lbl_now_playing.setText(msg)

    # ── Cleanup ──────────────────────────────────────────

    def closeEvent(self, event):
        self._poll_timer.stop()
        self._cancel_waveform()
        self._close_preview()
        self.vlc_player.stop()
        # Detach the main player from the AudioRouter so its cached
        # sink-input id doesn't outlive us.
        try:
            self._router.detach(self._vlc_mp())
        except Exception:
            pass
        self.config.visible_columns = self._track_table.get_visible_columns()
        self.config.save()
        # Persist queue
        self.db.save_queue(self._queue_panel.queue_paths())
        # Dump performance summary
        perf.dump()
        super().closeEvent(event)
