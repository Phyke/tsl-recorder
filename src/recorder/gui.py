"""
Unified POC1 app — Setup / Record / Library in one window.

Launch:
  uv run recorder
  uv run python -m recorder
"""

import argparse
import contextlib
import html
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import numpy as np
from pydantic import ValidationError
from PySide6.QtCore import QEvent, QLocale, QObject, QRegularExpression, Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QRegularExpressionValidator, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QStackedWidget,
    QTabBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from recorder import ui_bridge
from recorder.bag_recorder import BUILD_ID
from recorder.cards import CameraCard
from recorder.config import PreviewSettings, RecordingSettings, Settings, load_settings, save_settings, settings
from recorder.devices import (
    PreviewOpenCancelledError,
    clear_preview_cancel,
    is_fhd_high_rate,
    request_preview_cancel,
    too_many_1080p120,
)
from recorder.library import LibraryPage
from recorder.pipeline import DROP_KEYS
from recorder.preview_draw import bgr_to_rgb_fit, camera_values
from recorder.quiet import configure_app_logging, silence_opencv
from recorder.record_tile import LAST_TAKE_NAMES, QUEUE_NAMES, RecordTile
from recorder.review import show_review_prompt
from recorder.session import CameraSlot, MultiCamSession
from recorder.theme import (
    ACCENT,
    ACCENT_SOFT,
    AMBER,
    BG,
    BLUE,
    BORDER,
    GREEN,
    INK,
    MUTED,
    PANEL,
    RED,
    SURFACE,
    NoWheelComboBox,
    button,
    font,
    font_size,
    frame,
    label,
    set_font_size,
    set_label_colors,
    show_text,
    text_size,
)
from recorder.ui_bridge import call_in_ui
from recorder.user_messages import (
    bag_file_missing,
    capture_not_120_status,
    no_frames_captured_message,
    preview_failed_message,
)
from recorder.win_names import ffmpeg_available

configure_app_logging()
logger = logging.getLogger("poc1.app")

# The Settings fields of each page of the Settings tab, for the Reset buttons. The Save folder is not on a page.
_PAGE_FIELDS = {
    "General": ("station", "camera_slots"),
    "Interface": ("font_size",),
    "Preview": ("preview_realsense", "preview_elgato", "preview_other"),
    "Recording": ("recording_realsense", "recording_elgato", "recording_other"),
}

# The badge in the header of a Record tile: the camera now (Pipeline.record_status), as the text, the text color, the
# background. Gray: no recording possible. Green: ready, also after a save or a Discard. Red: recording. Amber: a start or a
# stop in progress.
_RECORD_BADGES = {
    "preview_off": ("Preview off", "#334155", "#e2e8f0"),
    "not_armed": ("Not armed", "#334155", "#e2e8f0"),
    "ready": ("Ready", "#065f46", "#d1fae5"),
    "starting": ("Starting", "#92400e", "#fef3c7"),
    "recording": ("● Recording", "#ffffff", "#dc2626"),
    "stopping": ("Stopping", "#ffffff", "#d97706"),
    "draining_mp4": ("Draining MP4", "#ffffff", "#d97706"),
    "finishing_db3": ("Finishing .db3", "#ffffff", "#d97706"),
    "saving": ("Saving", "#ffffff", "#d97706"),
    "fixing_fps": ("Fixing fps", "#ffffff", "#d97706"),
    "failed": ("Failed", "#ffffff", "#7f1d1d"),
}

# The phases that end a take, and the result badge of each in the Last take group of a Record tile.
_TAKE_RESULTS = {
    "saved": ("Saved", "#ffffff", "#16a34a"),
    "saved_dropped": ("Saved with drops", "#ffffff", "#ea580c"),
    "failed": ("Failed", "#ffffff", "#7f1d1d"),
    "discarded": ("Discarded", "#334155", "#e2e8f0"),
}

# The status bar text after Start preview: the previews that show video, of the previews that opened.
def _preview_count_text(live: int, opened: int) -> str:
    text = f"{live} preview(s) showing video"
    if opened > live:
        text += f" ({opened - live} opened but no frames yet — wait or restart preview)"
    return f"{text}.\nOpen Record when ready."


# The largest frame of each camera type (list_realsense_modes and list_uvc_modes), for the RAM note of the MP4 queue.
_LARGEST_FRAMES = {"recording_realsense": (1280, 720), "recording_elgato": (1920, 1080), "recording_other": (1920, 1080)}


def _ask_yes_no(parent: QWidget, title: str, text: str) -> bool:
    answer = QMessageBox.question(
        parent, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    return answer == QMessageBox.StandardButton.Yes


# A widget inside a container with outer margins (the padx / pady of a Tk pack).
def _margin(widget: QWidget, left: int, top: int, right: int, bottom: int) -> QWidget:
    box = QWidget()
    layout = QVBoxLayout(box)
    layout.setContentsMargins(left, top, right, bottom)
    layout.setSpacing(0)
    layout.addWidget(widget)
    return box


class AppWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.close_handler: Callable[[], bool] | None = None

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self.close_handler is not None and not self.close_handler():
            event.ignore()
            return
        event.accept()


# The mouse wheel scrolls the Setup cards from anywhere on the Setup page (Tk bind_all("<MouseWheel>")).
class _WheelFilter(QObject):
    def __init__(self, app: UnifiedApp) -> None:
        super().__init__()
        self.app = app

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() != QEvent.Type.Wheel or not isinstance(watched, QWidget):
            return False
        return self.app.on_mousewheel(watched, event)


class UnifiedApp:
    """One comfortable shell over the existing multi-cam + library pipelines."""

    def __init__(self, root: AppWindow, n_slots: int = 2, out_dir: Path | None = None, settings_path: Path | None = None) -> None:
        self.root = root
        # With no settings_path (a test run), no change is saved. main() loads the file into settings before this.
        self.settings_path = settings_path
        self.session = MultiCamSession(
            n_slots=n_slots,
            out_dir=out_dir or settings.default_save_folder,
        )
        self.session.station = settings.station
        self.cards: list[CameraCard] = []
        self.busy = False
        self._stopping = False
        self.last_reports: dict[str, dict] = {}
        self._closing = False
        self._record_tiles: list[RecordTile] = []
        # The frame that each Record tile shows now and the video size it was drawn for, and the count of UI ticks.
        self._record_tile_frames: list[tuple[np.ndarray, tuple[int, int]] | None] = []
        self._tick_count = 0
        # The start of the file names of each camera of the running take (slot id -> "12-m"), set when Record starts.
        self._take_names: dict[int, str] = {}
        # The last take of each camera, for the Last take group: slot id -> (take name, result phase, report, the codec
        # that the Recording settings asked for).
        self._last_takes: dict[int, tuple[str, str, dict, str]] = {}
        # The message line of the Record tab: the status text (set_status), and the Record check text with its color.
        self._record_status_text = "Start on Setup: refresh cameras, start previews, then Record."
        self._record_tip: tuple[str, str] = ("", MUTED)
        # Settings > Recording: the changes that wait for Apply, (settings key, field) -> the new value.
        self._recording_pending: dict[tuple[str, str], object] = {}
        # The start of the running take (time.monotonic), for the take length on the Record tab. None when no take runs.
        self._record_t0: float | None = None
        # The sentence number before the +1 of the last successful save, so Discard take can set it back. None: no +1.
        self._sentence_advanced_from: int | None = None
        # The preview count message that waits for more previews to show video (see _refresh_preview_note), or None.
        self._preview_note: str | None = None
        # The tab that the status bar message is for (set_status), or None for a message of the whole app.
        self._status_tab: QWidget | None = None

        root.setWindowTitle(f"POC1 Recorder — {BUILD_ID}")
        root.resize(1240, 860)
        root.setMinimumSize(980, 700)
        root.close_handler = self._on_close
        set_font_size(QApplication.instance(), settings.font_size)

        central = QWidget(root)
        central.setObjectName("central")
        central.setStyleSheet(f"QWidget#central {{ background: {BG}; }}")
        root.setCentralWidget(central)
        self._shell = QVBoxLayout(central)
        self._shell.setContentsMargins(0, 0, 0, 0)
        self._shell.setSpacing(0)

        self._build_chrome()
        self._build_pages()
        self.rebuild_cards(auto_assign=False)
        self.refresh_cameras(initial=True)
        self.library.sync_folder(self.session.out_dir)
        self.refresh_record_gate()
        self._wheel_filter = _WheelFilter(self)
        QApplication.instance().installEventFilter(self._wheel_filter)
        # A precise timer: a coarse timer at 27 ms ran 32.5 times each second, not 37.
        self._tick_timer = QTimer(self.root)
        self._tick_timer.setSingleShot(True)
        self._tick_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._tick_timer.timeout.connect(self._tick)
        self._tick()

    # ── chrome ───────────────────────────────────────────────────────────

    # One header line: the app name, the tabs, the camera count, and the build id. The tabs of the notebook are in the
    # header (tab_bar), so the notebook hides its own tab bar.
    def _build_chrome(self) -> None:
        header, row = frame(None, PANEL, border=True, padx=16, kind="h")
        self._shell.addWidget(header)
        row.setSpacing(16)
        row.addWidget(label(header, "POC1 Recorder", fg=INK, font_spec=("Segoe UI Semibold", 9)))
        self.tab_bar = QTabBar(header)
        self.tab_bar.setObjectName("headerTabs")
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setExpanding(False)
        row.addWidget(self.tab_bar, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch(1)
        self.count_label = label(
            header, "", fg=ACCENT, bg=ACCENT_SOFT, font_spec=("Segoe UI Semibold", 6), padx=10, pady=4
        )
        # The badge keeps its own height, in the middle of the header.
        row.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(label(header, BUILD_ID, fg=MUTED, font_spec=("Segoe UI", 6)))

        self.notebook = QTabWidget()
        self.notebook.tabBar().hide()
        self._shell.addWidget(_margin(self.notebook, 12, 8, 12, 8), 1)

        self.status_bar, status_layout = frame(None, SURFACE, padx=16, pady=8)
        self.status_label = label(
            self.status_bar,
            "Start on Setup: refresh cameras, start previews, then Record.",
            fg=INK,
            font_spec=("Segoe UI", 9),
        )
        status_layout.addWidget(self.status_label)
        self._shell.addWidget(self.status_bar)

    def _build_pages(self) -> None:
        self.setup_page = QWidget()
        self.record_page = QWidget()
        self.library_page = QWidget()
        self.settings_page = QWidget()
        self.help_page = QWidget()
        for page in (self.setup_page, self.record_page, self.library_page, self.settings_page, self.help_page):
            page.setObjectName("page")
            page.setStyleSheet(f"QWidget#page {{ background: {BG}; }}")
        for page, name in (
            (self.setup_page, "Setup"),
            (self.record_page, "Record"),
            (self.library_page, "Library"),
            (self.settings_page, "Settings"),
            (self.help_page, "How to use"),
        ):
            self.notebook.addTab(page, name)
            self.tab_bar.addTab(name)

        self._build_setup()
        self._build_record()
        self.library = LibraryPage(self.library_page, self)
        library_layout = QVBoxLayout(self.library_page)
        library_layout.setContentsMargins(0, 0, 0, 0)
        library_layout.addWidget(self.library)
        self._build_settings()
        self._build_help()
        self.notebook.currentChanged.connect(lambda _index: self._on_tab())
        self.tab_bar.currentChanged.connect(self.notebook.setCurrentIndex)
        self.notebook.currentChanged.connect(self.tab_bar.setCurrentIndex)

    # The How to use tab: the texts that were on the Setup tab (the steps bar, the Advanced box), on the Record tab
    # (the multi-camera rules), and in each camera card (the bag note). One sentence on each line.
    def _build_help(self) -> None:
        sections = (
            (
                "Steps",
                (
                    "1) Refresh cameras",
                    "2) Pick device & configuration",
                    "3) Check Armed on cameras to record",
                    "4) Start preview until live",
                    "5) Go to Record",
                ),
            ),
            (
                "Multi-camera",
                (
                    "Multi-cam: RealSense/webcam @30 (or @60 if the device has it) + Elgato 1080p120 together.",
                    "Do not arm two 1080p@120 cameras.",
                    "HDMI must be 1080p120 for true Elgato 120.",
                ),
            ),
            (
                "Also save bag with MP4",
                (
                    "On Record only.",
                    "RealSense: Intel SDK .db3/.bag (USB3).",
                    "Elgato: ROS2 color folder *_color (not Intel .bag).",
                ),
            ),
            (
                "Library",
                (
                    "Select MP4 → Play.",
                    "Select RealSense .db3/.bag → Export to MP4 → Play.",
                ),
            ),
            (
                "Advanced",
                (
                    "MP4 + optional RealSense .db3/.bag stay in the save folder.",
                    "JSON reports and sysmon CSV go in a meta/ subfolder.",
                    "Close RealSense Viewer before Record so Elgato is not locked.",
                ),
            ),
        )
        page, page_layout = frame(None, PANEL, border=True, padx=16, pady=12)
        for index, (title, lines) in enumerate(sections):
            if index:
                page_layout.addSpacing(16)
            page_layout.addWidget(label(page, title, fg=INK, font_spec=("Segoe UI Semibold", 12)))
            page_layout.addSpacing(6)
            page_layout.addWidget(label(page, "\n".join(lines), fg=INK, font_spec=("Segoe UI", 10), wrap=True))
        page_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(page)
        layout = QVBoxLayout(self.help_page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(scroll)

    # The Settings tab: a list of setting groups on the left, and the page of the selected group on the right.
    def _build_settings(self) -> None:
        row = QHBoxLayout(self.settings_page)
        row.setContentsMargins(8, 8, 8, 8)
        row.setSpacing(8)
        self.settings_list = QListWidget()
        self.settings_list.setFont(font(("Segoe UI", 10)))
        text_size(self.settings_list, chars=25, pad=5)
        self.settings_list.setStyleSheet(
            f"QListWidget {{ background: {PANEL}; border: 1px solid {BORDER}; outline: 0; }}"
            f"QListWidget::item {{ color: {INK}; padding: 8px 12px; }}"
            f"QListWidget::item:selected {{ background: {ACCENT_SOFT}; color: {ACCENT}; }}"
        )
        self.settings_stack = QStackedWidget()
        # Each list of the pages, with its field: (list, Settings field, field of a camera type or None). A reset reads it.
        self._setting_combos: list[tuple[NoWheelComboBox, str, str | None]] = []
        # Each page: the name, the column heads (or none), and the rows.
        pages = (
            ("General", (), self._general_rows()),
            ("Interface", (), self._interface_rows()),
            ("Preview", ("RealSense", "Elgato", "Other"), self._preview_rows()),
            ("Recording", ("RealSense", "Elgato", "Other"), self._recording_rows()),
        )
        for name, heads, rows in pages:
            self.settings_list.addItem(name)
            page, page_layout = frame(None, PANEL, border=True, padx=16, pady=12)
            page_layout.addLayout(self._settings_title_row(page, name))
            page_layout.addSpacing(12)
            # One row for each setting: the name, one list of choices for each column (None: an empty cell), and a note
            # (a text, or a label that the page changes).
            grid = QGridLayout()
            grid.setHorizontalSpacing(8)
            grid.setVerticalSpacing(8)
            for column, head in enumerate(heads, 1):
                grid.addWidget(label(page, head, fg=INK, font_spec=("Segoe UI Semibold", 9)), 0, column)
            columns = max(len(combos) for _text, combos, _note in rows)
            for index, (text, combos, note) in enumerate(rows, 1 if heads else 0):
                grid.addWidget(label(page, text, fg=INK), index, 0)
                for column, combo in enumerate(combos, 1):
                    if combo is not None:
                        grid.addWidget(combo, index, column)
                grid.addWidget(note if isinstance(note, QLabel) else label(page, note, fg=MUTED, wrap=True), index, columns + 1)
            # The note column takes the free width, so a long note wraps and does not cut the other columns.
            grid.setColumnStretch(columns + 1, 1)
            page_layout.addLayout(grid)
            page_layout.addSpacing(16)
            reset_row = QHBoxLayout()
            reset_row.addWidget(button(page, "Reset this page to defaults", partial(self._reset_settings, [name]), color="#475569"))
            reset_row.addStretch(1)
            page_layout.addLayout(reset_row)
            page_layout.addStretch(1)
            # A scroll area, so a page with 2-line notes keeps its full row heights in a short window.
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.Shape.NoFrame)
            scroll.setWidget(page)
            self.settings_stack.addWidget(scroll)
        self.settings_list.currentRowChanged.connect(self.settings_stack.setCurrentIndex)
        self.settings_list.setCurrentRow(0)
        # The list of pages, and under it the button that resets all pages.
        side = QVBoxLayout()
        side.setSpacing(8)
        side.addWidget(self.settings_list, 1)
        side.addWidget(button(None, "Reset all settings to defaults", partial(self._reset_settings, list(_PAGE_FIELDS)), color="#475569"))
        row.addLayout(side)
        row.addWidget(self.settings_stack, 1)

    # The page title. The Recording changes wait for Apply, so its title row also has the Apply button and the count of
    # the changes that wait. The button is at the top, because the page scrolls.
    def _settings_title_row(self, page: QWidget, name: str) -> QHBoxLayout:
        title_row = QHBoxLayout()
        title_row.addWidget(label(page, name, fg=INK, font_spec=("Segoe UI Semibold", 12)))
        if name == "Recording":
            title_row.addSpacing(16)
            self.recording_apply_btn = button(page, "Apply", self._apply_recording_settings, color=BLUE, state="disabled")
            title_row.addWidget(self.recording_apply_btn)
            title_row.addSpacing(12)
            self.recording_pending_label = label(page, "", fg=AMBER)
            title_row.addWidget(self.recording_pending_label)
        title_row.addStretch(1)
        return title_row

    # Set the fields of the pages to their defaults, apply them, show them in the lists, and save settings.json.
    # The Save folder of the Setup tab does not change.
    def _reset_settings(self, pages: list[str]) -> None:
        what = f"the {pages[0]} settings" if len(pages) == 1 else "all the settings of the Settings tab"
        if not _ask_yes_no(self.root, "Reset to defaults", f"Reset {what} to the defaults?"):
            return
        for page in pages:
            for field in _PAGE_FIELDS[page]:
                default = Settings.model_fields[field].get_default(call_default_factory=True)
                if page == "Recording":
                    self._pend_recording_defaults(field, default)
                else:
                    setattr(settings, field, default)
        if "General" in pages:
            self.session.station = settings.station
        if "Interface" in pages:
            set_font_size(QApplication.instance(), settings.font_size)
        for combo, key, field in self._setting_combos:
            combo.setCurrentIndex(combo.findData(self._shown_setting(key, field)))
        self._update_queue_notes()
        self._refresh_recording_apply()
        if self.settings_path is not None:
            save_settings(self.settings_path)

    def _general_rows(self) -> list[tuple[str, list[NoWheelComboBox], str]]:
        self.station_combo = NoWheelComboBox()
        self.station_combo.setMinimumContentsLength(10)
        self.station_combo.addItem("Not set", "")
        for station in settings.stations:
            self.station_combo.addItem(station, station)
        self.station_combo.setCurrentIndex(self.station_combo.findData(settings.station))
        self.station_combo.activated.connect(lambda index: self._set_station(self.station_combo.itemData(index)))
        self.slots_combo = NoWheelComboBox()
        self.slots_combo.setMinimumContentsLength(4)
        for count in range(settings.camera_slot_range[0], settings.camera_slot_range[1] + 1):
            self.slots_combo.addItem(str(count), count)
        self.slots_combo.setCurrentIndex(self.slots_combo.findData(settings.camera_slots))
        self.slots_combo.activated.connect(lambda index: self._save_setting("camera_slots", self.slots_combo.itemData(index)))
        self._setting_combos += [(self.station_combo, "station", None), (self.slots_combo, "camera_slots", None)]
        return [
            ("Station", [self.station_combo], "Written into each recording report."),
            ("Camera slots at start", [self.slots_combo], "Applies at the next start."),
        ]

    # The font size of the whole app, in points of the base text. A size picked from the list applies at once.
    # A list and not a spin box: a font change moves the whole page, so spin box arrows move away from the mouse after each click.
    def _interface_rows(self) -> list[tuple[str, list[NoWheelComboBox], str]]:
        self.font_size_combo = NoWheelComboBox()
        self.font_size_combo.setMinimumContentsLength(6)
        for size in range(settings.font_size_range[0], settings.font_size_range[1] + 1):
            self.font_size_combo.addItem(f"{size} pt", size)
        self.font_size_combo.setCurrentIndex(self.font_size_combo.findData(font_size()))
        self.font_size_combo.activated.connect(lambda index: self._set_font_size(self.font_size_combo.itemData(index)))
        self._setting_combos.append((self.font_size_combo, "font_size", None))
        return [("Font size", [self.font_size_combo], "")]

    # The preview settings of each camera type: one row for each setting, one column for each type.
    # A change applies at the next preview frame.
    def _preview_rows(self) -> list[tuple[str, list[NoWheelComboBox], str]]:
        fields = (
            ("Preview fps", "fps", [(f"{fps} fps", fps) for fps in PreviewSettings.fps_choices], "Preview frames each second."),
            (
                "Preview resolution",
                "scale_percent",
                [(f"x{percent / 100:g}", percent) for percent in PreviewSettings.scale_choices],
                "The preview copy, as a part of the camera frame size.",
            ),
        )
        rows = []
        for text, field, choices, note in fields:
            combos = []
            for key in ("preview_realsense", "preview_elgato", "preview_other"):
                combo = NoWheelComboBox()
                combo.setMinimumContentsLength(7)
                for choice_text, value in choices:
                    combo.addItem(choice_text, value)
                combo.setCurrentIndex(combo.findData(getattr(getattr(settings, key), field)))
                combo.activated.connect(partial(self._set_preview_setting, key, field, combo))
                combos.append(combo)
                self._setting_combos.append((combo, key, field))
            rows.append((text, combos, note))
        return rows

    def _set_preview_setting(self, key: str, field: str, combo: NoWheelComboBox, index: int) -> None:
        setattr(getattr(settings, key), field, combo.itemData(index))
        if self.settings_path is not None:
            save_settings(self.settings_path)

    # The recording settings of each camera type: one row for each setting, one column for each type.
    # A row has a list only in the columns of the camera types that use the setting.
    def _recording_rows(self) -> list[tuple[str, list[NoWheelComboBox | None], str | QLabel]]:
        keys = ("recording_realsense", "recording_elgato", "recording_other")
        all_types = set(keys)
        uvc = {"recording_elgato", "recording_other"}
        elgato = {"recording_elgato"}
        rec = RecordingSettings
        queue_items = [(str(frames), frames) for frames in rec.queue_choices]
        buffer_items = [(str(frames), frames) for frames in rec.buffer_choices]
        drain_items = [(f"{seconds} s", seconds) for seconds in rec.drain_s_choices]
        start_note = "Next Start preview."
        record_note = "Next Record."
        # A None note: the RAM note of an MP4 queue row (see _update_queue_notes).
        fields = (
            ("MP4 queue (frames)", "mp4_queue_frames", queue_items, all_types, None),
            ("MP4 queue, deep rate (frames)", "mp4_queue_frames_deep", queue_items, all_types, None),
            (
                "Deep rate from",
                "deep_buffer_fps",
                [(f"{fps} fps", fps) for fps in rec.deep_fps_choices],
                all_types,
                f"The deep queue and the deep driver buffer apply at this fps or more.\n{start_note}",
            ),
            ("Driver buffer (frames)", "driver_buffer_frames", buffer_items, uvc, f"The OpenCV camera buffer.\n{start_note}"),
            ("Driver buffer, deep rate (frames)", "driver_buffer_frames_deep", buffer_items, uvc, start_note),
            (
                "OBS-pin driver buffer (frames)",
                "obs_pin_buffer_frames",
                buffer_items,
                elgato,
                f"The Elgato open at {settings.high_rate_fps} fps or more.\n{start_note}",
            ),
            (
                "ffmpeg input buffer",
                "dshow_rtbufsize",
                [(size, size) for size in rec.rtbufsize_choices],
                elgato,
                f"ffmpeg -rtbufsize.\n150M delayed the preview by 1 to 3 s.\n{start_note}",
            ),
            (
                "ffmpeg frame queue (frames)",
                "ffmpeg_queue_frames",
                [(str(frames), frames) for frames in rec.ffmpeg_queue_choices],
                elgato,
                f"Frames between ffmpeg and Python.\n{start_note}",
            ),
            (".db3 queue (frames)", "db3_queue_frames", queue_items, elgato, f"JPEG frames that wait for the .db3 write.\n{record_note}"),
            (".db3 JPEG quality", "db3_jpeg_quality", [(str(q), q) for q in rec.jpeg_quality_choices], elgato, record_note),
            (".db3 drain limit at Stop", "db3_drain_s", drain_items, elgato, record_note),
            (
                "MP4 drain limit at Stop",
                "mp4_drain_s",
                drain_items,
                all_types,
                f"The frames still in the queue after this time are lost.\n{record_note}",
            ),
            (
                "MP4 codec",
                "mp4_codec",
                [("Auto", "auto"), ("mp4v", "mp4v")],
                all_types,
                f"Auto: H.264 when the OpenH264 DLL is present, else mp4v.\n{record_note}",
            ),
            (
                "System monitor interval",
                "monitor_interval_ms",
                [(f"{ms} ms", ms) for ms in rec.monitor_ms_choices],
                all_types,
                f"CPU, RAM and disk samples in the monitor CSV.\n{record_note}",
            ),
        )
        # The fields that apply at the next Start preview: a change to one of them makes Apply stop the previews.
        self._recording_restart_fields = {
            field for _text, field, _choices, _used_by, note in fields if note is None or note.endswith(start_note)
        }
        self._queue_notes: dict[str, QLabel] = {}
        rows: list[tuple[str, list[NoWheelComboBox | None], str | QLabel]] = []
        for text, field, choices, used_by, note in fields:
            combos: list[NoWheelComboBox | None] = []
            for key in keys:
                if key not in used_by:
                    combos.append(None)
                    continue
                combo = NoWheelComboBox()
                combo.setMinimumContentsLength(7)
                for choice_text, value in choices:
                    combo.addItem(choice_text, value)
                combo.setCurrentIndex(combo.findData(getattr(getattr(settings, key), field)))
                combo.activated.connect(partial(self._set_recording_setting, key, field, combo))
                combos.append(combo)
                self._setting_combos.append((combo, key, field))
            note_widget: str | QLabel = note if note is not None else label(None, "", fg=MUTED, wrap=True)
            if note is None:
                self._queue_notes[field] = note_widget
            rows.append((text, combos, note_widget))
        self._update_queue_notes()
        return rows

    # A change on the Recording page waits for Apply. A value that is the same as the current setting does not wait.
    def _set_recording_setting(self, key: str, field: str, combo: NoWheelComboBox, index: int) -> None:
        value = combo.itemData(index)
        if value == getattr(getattr(settings, key), field):
            self._recording_pending.pop((key, field), None)
        else:
            self._recording_pending[(key, field)] = value
        self._update_queue_notes()
        self._refresh_recording_apply()

    # The value that the Recording page shows: the change that waits for Apply, else the current setting.
    def _recording_value(self, key: str, field: str) -> object:
        return self._recording_pending.get((key, field), getattr(getattr(settings, key), field))

    # The value that a list of a Settings page shows. The Recording lists show the changes that wait for Apply.
    def _shown_setting(self, key: str, field: str | None) -> object:
        if field is None:
            return getattr(settings, key)
        if key in _PAGE_FIELDS["Recording"]:
            return self._recording_value(key, field)
        return getattr(getattr(settings, key), field)

    # A reset of the Recording page waits for Apply: each default that is not the current value becomes a change that waits.
    def _pend_recording_defaults(self, key: str, default: RecordingSettings) -> None:
        current = getattr(settings, key)
        for field in type(default).model_fields:
            value = getattr(default, field)
            if value == getattr(current, field):
                self._recording_pending.pop((key, field), None)
            else:
                self._recording_pending[(key, field)] = value

    # Apply is on when changes wait and no preview starts and no recording runs.
    def _refresh_recording_apply(self, *, blocked: bool | None = None) -> None:
        if blocked is None:
            blocked = self.busy or self.session.is_recording
        count = len(self._recording_pending)
        self.recording_apply_btn.setEnabled(count > 0 and not blocked)
        lines = [f"{count} change(s) wait for Apply."] if count else []
        if count and blocked:
            lines.append("Apply is off while a preview starts or a recording runs.")
        self.recording_pending_label.setText("\n".join(lines))

    # Write the changes that wait and save settings.json.
    # When a change applies at the next Start preview, stop all running previews, and tell the user to start them again.
    def _apply_recording_settings(self) -> None:
        if not self._recording_pending or self.busy or self.session.is_recording:
            return
        restart = any(field in self._recording_restart_fields for _key, field in self._recording_pending)
        for (key, field), value in self._recording_pending.items():
            setattr(getattr(settings, key), field, value)
        self._recording_pending.clear()
        if self.settings_path is not None:
            save_settings(self.settings_path)
        self._update_queue_notes()
        self._refresh_recording_apply()
        if restart and self.session.previews_running:
            self.stop_all_previews()
            self.set_status("Recording settings applied, and all previews stopped.\nStart each preview again on the Setup tab.")
        elif restart:
            self.set_status("Recording settings applied.\nThey take effect at the next Start preview.")
        else:
            self.set_status("Recording settings applied.\nThey take effect at the next Record.")

    # The RAM of a full MP4 queue for each camera type: the frames x the largest frame in BGR (3 bytes a pixel).
    def _update_queue_notes(self) -> None:
        for field, note in self._queue_notes.items():
            sizes = [
                f"{self._recording_value(key, field) * width * height * 3 / 1e9:.1f}"
                for key, (width, height) in _LARGEST_FRAMES.items()
            ]
            note.setText(f"A full queue uses {', '.join(sizes)} GB of RAM (BGR, largest mode).\nNext Start preview.")

    def _set_station(self, station: str) -> None:
        self.session.station = station
        self._save_setting("station", station)

    def _set_font_size(self, size: int) -> None:
        set_font_size(QApplication.instance(), size)
        self._save_setting("font_size", size)

    def _save_setting(self, key: str, value: int | str) -> None:
        setattr(settings, key, value)
        if self.settings_path is not None:
            save_settings(self.settings_path)

    # The Save folder of the Setup tab is saved, so the next start opens with it.
    def _remember_save_folder(self) -> None:
        folder = self.out_entry.text().strip()
        if not folder:
            return
        folder = str(Path(folder).expanduser().resolve())
        if folder != settings.save_folder:
            self._save_setting("save_folder", folder)

    def _build_setup(self) -> None:
        page = QVBoxLayout(self.setup_page)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(0)

        folder, folder_row = frame(None, BG, padx=8, pady=10, kind="h")
        page.addWidget(folder)
        folder_row.addWidget(label(folder, "Save folder", fg=MUTED, font_spec=("Segoe UI Semibold", 9)))
        folder_row.addSpacing(10)
        self.out_entry = QLineEdit(str(self.session.out_dir.resolve()), folder)
        self.out_entry.setFont(font(("Segoe UI", 9)))
        self.out_entry.editingFinished.connect(self._remember_save_folder)
        folder_row.addWidget(self.out_entry, 1)
        folder_row.addSpacing(10)
        folder_row.addWidget(button(folder, "Browse…", self.browse_folder, color="#475569"))

        toolbar, toolbar_row = frame(None, BG, padx=8, pady=4, kind="h")
        page.addWidget(toolbar)
        self.refresh_btn = button(toolbar, "Refresh cameras", self.refresh_cameras, color="#475569")
        toolbar_row.addWidget(self.refresh_btn)
        toolbar_row.addSpacing(6)
        self.add_btn = button(toolbar, "Add camera", self.add_camera, color=ACCENT)
        toolbar_row.addWidget(self.add_btn)
        toolbar_row.addSpacing(6)
        self.start_all_btn = button(toolbar, "Start all previews", self.start_all_previews, color=BLUE)
        toolbar_row.addWidget(self.start_all_btn)
        toolbar_row.addSpacing(6)
        self.stop_all_btn = button(toolbar, "Stop all previews", self.stop_all_previews, color="#475569")
        toolbar_row.addWidget(self.stop_all_btn)
        toolbar_row.addStretch(1)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setStyleSheet(f"QScrollArea {{ background: {BG}; }}")
        holder = QWidget()
        holder.setObjectName("cardsHolder")
        holder.setStyleSheet(f"QWidget#cardsHolder {{ background: {BG}; }}")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_frame = QWidget(holder)
        self.cards_grid = QGridLayout(self.cards_frame)
        self.cards_grid.setContentsMargins(0, 0, 0, 0)
        self.cards_grid.setSpacing(12)
        # The cards take the free height of the page (no empty space under them), so the previews grow with the window.
        holder_layout.addWidget(self.cards_frame, 1)
        self.scroll.setWidget(holder)
        page.addWidget(_margin(self.scroll, 4, 8, 4, 8), 1)

    def _build_record(self) -> None:
        page = QVBoxLayout(self.record_page)
        page.setContentsMargins(0, 0, 0, 0)
        page.setSpacing(8)

        # The top row: the topic (the name of the save folder), the sentence number of the next take (a plain number, or
        # empty) with − and +, the take length, and the Record, Stop and Discard take buttons.
        actions, actions_row = frame(None, BG, kind="h")
        page.addWidget(actions)
        actions_row.setSpacing(12)
        topic_box, topic_row = frame(actions, "#dbeafe", padx=14, pady=2, kind="h")
        topic_box.setStyleSheet(f"QFrame#{topic_box.objectName()} {{ background: #dbeafe; border: 1px solid #93c5fd; }}")
        topic_row.setSpacing(10)
        topic_row.addWidget(label(topic_box, "Topic", fg="#1e3a8a", font_spec=("Segoe UI Semibold", 7)))
        self.topic_label = label(topic_box, "", fg=INK, font_spec=("Segoe UI Semibold", 10))
        topic_row.addWidget(self.topic_label)
        actions_row.addWidget(topic_box)
        sentence_row = QHBoxLayout()
        sentence_row.setSpacing(6)
        sentence_row.setContentsMargins(8, 0, 8, 0)
        actions_row.addLayout(sentence_row)
        sentence_row.addWidget(label(actions, "Sentence", font_spec=("Segoe UI Semibold", 8)))
        self.sentence_entry = QLineEdit("" if settings.sentence_number is None else str(settings.sentence_number), actions)
        self.sentence_entry.setFont(font(("Segoe UI Semibold", 10)))
        self.sentence_entry.setValidator(QRegularExpressionValidator(QRegularExpression(r"0|[1-9][0-9]{0,5}"), self.sentence_entry))
        text_size(self.sentence_entry, chars=6, pad=12)
        self.sentence_entry.textChanged.connect(self._sentence_changed)
        sentence_row.addWidget(self.sentence_entry)
        self.sentence_minus_btn = button(actions, "−", partial(self._step_sentence, -1), color="#475569", padx=12)
        sentence_row.addWidget(self.sentence_minus_btn)
        self.sentence_plus_btn = button(actions, "+", partial(self._step_sentence, 1), color="#475569", padx=12)
        sentence_row.addWidget(self.sentence_plus_btn)
        # The take length: it counts while Record runs, and it keeps the last value after Stop.
        self.record_time_label = label(actions, "", fg=RED, font_spec=("Segoe UI Semibold", 12))
        actions_row.addWidget(self.record_time_label)
        self.record_btn = button(
            actions,
            "●  Record",
            self.start_recording,
            color=RED,
            font=("Segoe UI Semibold", 9),
            padx=26,
            pady=8,
        )
        actions_row.addWidget(self.record_btn)
        self.stop_record_btn = button(
            actions,
            "■  Stop",
            self.stop_recording,
            color=GREEN,
            font=("Segoe UI Semibold", 9),
            padx=26,
            pady=8,
            state="disabled",
        )
        actions_row.addWidget(self.stop_record_btn)
        # Discard take: on during Record, and after a save until the next Record (see discard_take).
        self.discard_btn = button(
            actions,
            "✕  Discard take",
            self.discard_take,
            color="#7f1d1d",
            font=("Segoe UI Semibold", 9),
            padx=22,
            pady=8,
            state="disabled",
        )
        actions_row.addWidget(self.discard_btn)
        actions_row.addStretch(1)

        # The message line: the status text (set_status), then the Record check text (refresh_record_gate) in its color.
        # The status bar under the tabs is hidden on this tab (see _on_tab). A long text wraps.
        message, message_row = frame(None, PANEL, border=True, padx=10, pady=3, kind="h")
        page.addWidget(message)
        message_row.setSpacing(12)
        self.record_message_label = label(message, "", fg=INK, font_spec=("Segoe UI", 8), wrap=True)
        self.record_message_label.setTextFormat(Qt.TextFormat.RichText)
        message_row.addWidget(self.record_message_label, 1)
        message_row.addWidget(button(message, "Last report", self.show_report, color="#475569", font=("Segoe UI", 7), padx=12, pady=5))
        message_row.addWidget(
            button(message, "Open save folder", self.open_output_folder, color="#475569", font=("Segoe UI", 7), padx=12, pady=5)
        )
        self._show_record_message()

        self.record_grid = QWidget()
        self.record_grid_layout = QGridLayout(self.record_grid)
        self.record_grid_layout.setContentsMargins(0, 0, 0, 0)
        self.record_grid_layout.setSpacing(12)
        page.addWidget(self.record_grid, 1)

    # ── navigation helpers ───────────────────────────────────────────────

    # tab: the only tab that the message is for (the Library tab), or None for a message of the whole app. A message for a
    # tab shows only while that tab is open, and goes when the tab closes (see _on_tab).
    def set_status(self, text: str, *, tab: QWidget | None = None) -> None:
        notebook = getattr(self, "notebook", None)
        if tab is not None and (notebook is None or notebook.currentWidget() is not tab):
            return
        self.status_label.setText(text)
        self._status_tab = tab
        self._record_status_text = text
        self._show_record_message()

    # The message line of the Record tab: the status text, and the Record check text in its color (bold for a warning).
    # The lines of a text become one line.
    def _show_record_message(self) -> None:
        widget = getattr(self, "record_message_label", None)
        if widget is None:
            return
        parts = [html.escape(" ".join(self._record_status_text.splitlines()))] if self._record_status_text else []
        tip, fg = self._record_tip
        if tip:
            weight = "400" if fg == MUTED else "600"
            parts.append(f'<span style="color: {fg}; font-weight: {weight};">{html.escape(" ".join(tip.splitlines()))}</span>')
        text = "&nbsp;&nbsp;&nbsp;".join(parts)
        if widget.text() != text:
            widget.setText(text)

    # The take length on the Record tab, as mm:ss (h:mm:ss from 1 hour). fg changes the text color.
    def _show_record_time(self, fg: str | None = None) -> None:
        if self._record_t0 is None:
            return
        hours, rest = divmod(int(time.monotonic() - self._record_t0), 3600)
        minutes, seconds = divmod(rest, 60)
        text = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
        if self.record_time_label.text() != text:
            self.record_time_label.setText(text)
        if fg is not None:
            set_label_colors(self.record_time_label, fg)

    # A new sentence number (empty: None) is saved at once in settings.json.
    def _sentence_changed(self, text: str) -> None:
        settings.sentence_number = int(text) if text else None
        if self.settings_path is not None:
            save_settings(self.settings_path)
        self._show_record_names()

    # − and +: an empty number becomes 1 with +, and − stops at 0.
    def _step_sentence(self, delta: int) -> None:
        number = settings.sentence_number
        if number is None:
            if delta > 0:
                self.sentence_entry.setText("1")
            return
        self.sentence_entry.setText(str(max(0, number + delta)))

    # The Record tab names: the topic (the name of the save folder) in the top row, and in the header of each camera
    # tile, the start of its file name (of the running take while Record runs, else of the next take).
    def _show_record_names(self) -> None:
        folder = Path(self.out_entry.text().strip()).name
        topic = folder or "no save folder"
        if self.topic_label.text() != topic:
            self.topic_label.setText(topic)
        for slot, tile in zip(self.session.slots, self._record_tiles, strict=False):
            tile.show_take(self.session.file_prefix(slot))

    def _set_record_tip(self, text: str, fg: str = MUTED) -> None:
        self._record_tip = (text, fg)
        self._show_record_message()

    def show_library(self, path: Path | None = None) -> None:
        self.notebook.setCurrentWidget(self.library_page)
        self.library.sync_folder(Path(self.out_entry.text()))
        if path is not None:
            self.library.select_path(Path(path))

    def _on_tab(self) -> None:
        current = self.notebook.currentWidget()
        # The Record tab shows the status text in its message line.
        self.status_bar.setVisible(current is not self.record_page)
        # A Library message (the file count, the file that plays) is only for the Library tab: it goes when the tab closes.
        if self._status_tab is self.library_page and current is not self.library_page:
            self.set_status("")
        if current is self.library_page:
            self.library.sync_folder(Path(self.out_entry.text()))
        elif current is self.record_page:
            self.refresh_record_gate()
            self._rebuild_record_tiles()

    def on_mousewheel(self, watched: QWidget, event: QWheelEvent) -> bool:
        if self._closing or watched.window() is not self.root:
            return False
        if self.notebook.currentWidget() is not self.setup_page:
            return False
        if watched is self.scroll or self.scroll.isAncestorOf(watched):
            return False
        bar = self.scroll.verticalScrollBar()
        steps = int(-1 * (event.angleDelta().y() / 120))
        bar.setValue(bar.value() + steps * bar.singleStep() * 3)
        return True

    # ── setup actions ────────────────────────────────────────────────────

    def rebuild_cards(self, *, auto_assign: bool = False) -> None:
        for card in self.cards:
            self.cards_grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self.cards.clear()
        for col in range(2):
            self.cards_grid.setColumnStretch(col, 1)
        for index, slot in enumerate(self.session.slots):
            card = CameraCard(self.cards_frame, self, slot)
            self.cards_grid.addWidget(card, index // 2, index % 2)
            self.cards.append(card)
        for card in self.cards:
            card.load_devices(auto_assign=auto_assign)
        self.count_label.setText(f"{len(self.session.slots)} cameras")
        self._rebuild_record_tiles()
        self.refresh_record_gate()

    def add_camera(self) -> None:
        if self.busy:
            return
        try:
            self.session.add_slot()
            self.rebuild_cards(auto_assign=False)
            self.set_status(f"Camera {len(self.session.slots)} added.")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.root, "Add camera", str(exc))

    def remove_camera(self, slot_id: int) -> None:
        if self.busy:
            return
        if not _ask_yes_no(self.root, "Remove camera", f"Remove Camera {slot_id + 1}?"):
            return
        try:
            self.session.remove_slot(slot_id)
            self.rebuild_cards()
            self.set_status("Camera removed.")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.root, "Remove camera", str(exc))

    def refresh_cameras(self, *, initial: bool = False) -> None:
        if self.busy:
            return
        if self.session.previews_running:
            if not _ask_yes_no(self.root, "Refresh cameras", "This stops all previews.\nContinue?"):
                return
            self.session.stop_previews()
        self._set_busy(busy=True)
        self.set_status("Scanning cameras… (UI stays responsive)")

        def worker() -> None:
            devices: list = []
            error: str | None = None
            try:
                devices = self.session.refresh_devices(include_fake=True)
            except Exception as exc:
                logger.exception("camera refresh failed")
                error = str(exc)
            call_in_ui(
                lambda d=devices, err=error, init=initial: self._refresh_cameras_done(
                    d, err, initial=init
                )
            )

        threading.Thread(target=worker, name="app-refresh-cameras", daemon=True).start()

    def _refresh_cameras_done(
        self, devices: list, error: str | None, *, initial: bool
    ) -> None:
        self._set_busy(busy=False)
        if error:
            QMessageBox.critical(self.root, "Camera scan failed", error)
            return
        self.rebuild_cards(auto_assign=initial)
        real = [d for d in devices if d.kind != "fake"]
        rs_n = sum(1 for d in real if d.kind == "realsense")
        elg_n = sum(1 for d in real if d.device_tag == "elgato")
        uvc_n = sum(
            1
            for d in real
            if d.kind == "uvc" and d.device_tag not in {"elgato", "realsense-uvc"}
        )
        parts = []
        if rs_n:
            parts.append(f"RealSense x{rs_n}")
        if elg_n:
            parts.append(f"Elgato x{elg_n}")
        if uvc_n:
            parts.append(f"UVC x{uvc_n}")
        summary = ", ".join(parts) or "none yet"
        names = ", ".join(d.name for d in real[:4]) or "none yet"
        status = (
            f"Found {len(real)} camera(s) ({summary}): {names}.\n"
            "Start preview on each camera you plan to record."
        )
        if elg_n and sys.platform == "win32":
            try:
                if not ffmpeg_available():
                    status += (
                        "\nWarning: ffmpeg missing — Elgato open may fail; "
                        "install ffmpeg on PATH, then Refresh."
                    )
            except Exception:
                logger.debug("Could not check for ffmpeg", exc_info=True)
        self.set_status(status)

    def _clear_opening_placeholders(self) -> None:
        for card in self.cards:
            slot = self.session.slots[card.slot_id]
            if slot.pipeline is not None:
                continue
            try:
                text = str(card.preview.text() or "")
            except Exception:
                logger.debug("Could not read the preview text of camera slot %s", card.slot_id, exc_info=True)
                continue
            if "Opening" in text:
                show_text(card.preview, "Start preview to see live video")

    def _live_preview_count(self) -> int:
        return sum(
            1
            for s in self.session.slots
            if s.pipeline is not None and s.get_preview_frame() is not None
        )

    def browse_folder(self) -> None:
        if self.busy:
            return
        chosen = QFileDialog.getExistingDirectory(self.root, "", self.out_entry.text())
        if chosen:
            self.out_entry.setText(chosen)
            self.session.set_out_dir(chosen)
            self.library.sync_folder(Path(chosen))
            self._remember_save_folder()

    def _sync_all(self) -> None:
        self.session.set_out_dir(self.out_entry.text())
        for card in self.cards:
            card.sync_controls()

    def start_all_previews(self) -> None:
        if self.busy:
            return
        self._sync_all()
        clear_preview_cancel()
        self._set_busy(busy=True)
        self.set_status("Opening cameras… (UI stays responsive)")
        for card in self.cards:
            if self.session.slots[card.slot_id].pipeline is None:
                show_text(card.preview, "Opening camera…")

        def worker() -> None:
            error: str | None = None
            cancelled = False
            try:
                self.session.start_previews()
            except PreviewOpenCancelledError:
                cancelled = True
            except Exception as exc:
                logger.exception("start_previews failed")
                error = str(exc)
            if cancelled:
                try:
                    self.session.stop_previews()
                except Exception:
                    logger.exception("stop after cancel failed")
            call_in_ui(
                lambda err=error, was_cancelled=cancelled: self._previews_started(
                    err, cancelled=was_cancelled
                )
            )

        threading.Thread(target=worker, name="app-preview-start", daemon=True).start()

    def start_slot_preview_async(self, slot_id: int) -> None:
        if self.busy:
            return
        try:
            self.cards[slot_id].sync_controls()
        except Exception:
            logger.debug("Could not sync the controls of camera slot %s", slot_id, exc_info=True)
        clear_preview_cancel()
        self._set_busy(busy=True)
        self.set_status(f"Opening camera {slot_id + 1}…")
        with contextlib.suppress(RuntimeError):
            show_text(self.cards[slot_id].preview, "Opening camera…")

        def worker() -> None:
            error: str | None = None
            cancelled = False
            try:
                self.session.start_slot_preview(slot_id)
            except PreviewOpenCancelledError:
                cancelled = True
            except Exception as exc:
                logger.exception("start_slot_preview failed")
                error = str(exc)
            if cancelled:
                try:
                    self.session.stop_slot_preview(slot_id)
                except Exception:
                    logger.exception("stop slot after cancel failed")
            call_in_ui(
                lambda err=error, sid=slot_id, was_cancelled=cancelled: self._slot_preview_started(
                    sid, err, cancelled=was_cancelled
                )
            )

        threading.Thread(
            target=worker, name=f"app-preview-slot{slot_id}", daemon=True
        ).start()

    def _previews_started(self, error: str | None, *, cancelled: bool = False) -> None:
        self._set_busy(busy=False)
        clear_preview_cancel()
        self._clear_opening_placeholders()
        if cancelled:
            for card in self.cards:
                if self.session.slots[card.slot_id].pipeline is None:
                    show_text(card.preview, "Preview stopped")
            self.set_status("Preview open cancelled.")
            self.refresh_record_gate()
            return
        for card in self.cards:
            try:
                card.sync_opened_mode_from_source()
            except Exception:
                logger.debug("Could not sync the opened mode of camera slot %s", card.slot_id, exc_info=True)
        live = self._live_preview_count()
        opened = len([s for s in self.session.slots if s.pipeline])
        waiting = opened - live
        if error:
            msg = f"{live} preview(s) showing video"
            if waiting > 0:
                msg += f" ({waiting} opened but no frames yet)"
            self.set_status(f"{msg}.\nSome failed.")
            QMessageBox.critical(
                self.root,
                "Preview",
                error + "\n\nClose Zoom/Teams/Camera, Elgato 4K Capture Utility, "
                "and extra POC1 windows.\nFor Elgato: HDMI ON, install ffmpeg, "
                "Refresh, then try Camera 2 Start preview alone.",
            )
        else:
            text = _preview_count_text(live, opened)
            self.set_status(text)
            # The first frames often arrive after this message, so the UI tick writes it again (_refresh_preview_note).
            self._preview_note = text if waiting > 0 else None
        self.refresh_record_gate()

    # The preview count in the status bar after Start preview: written again when more previews show video, until all
    # previews show video, or until the status bar has a different message.
    def _refresh_preview_note(self) -> None:
        note = self._preview_note
        if note is None:
            return
        if self.status_label.text() != note:
            self._preview_note = None
            return
        live = self._live_preview_count()
        opened = len([s for s in self.session.slots if s.pipeline])
        text = _preview_count_text(live, opened)
        if text != note:
            self.set_status(text)
            self._preview_note = text if live < opened else None

    def _slot_preview_started(
        self, slot_id: int, error: str | None, *, cancelled: bool = False
    ) -> None:
        self._set_busy(busy=False)
        clear_preview_cancel()
        self._clear_opening_placeholders()
        if cancelled:
            with contextlib.suppress(RuntimeError):
                show_text(self.cards[slot_id].preview, "Preview stopped")
            self.set_status(f"Camera {slot_id + 1} open cancelled.")
            self.refresh_record_gate()
            return
        if error:
            self.set_status(f"Camera {slot_id + 1} preview failed.")
            slot = self.session.slots[slot_id]
            tag = getattr(slot.camera, "device_tag", "") if slot.camera else ""
            QMessageBox.critical(
                self.root,
                f"Camera {slot_id + 1}",
                preview_failed_message(error, device_tag=tag),
            )
        else:
            try:
                self.cards[slot_id].sync_opened_mode_from_source()
            except Exception:
                logger.debug("Could not sync the opened mode of camera slot %s", slot_id, exc_info=True)
            self.set_status(f"Camera {slot_id + 1} is live.")
            QTimer.singleShot(3500, self.root, lambda: self._warn_slot_if_no_frames(slot_id))
        self.refresh_record_gate()

    def _warn_slot_if_no_frames(self, slot_id: int) -> None:
        if slot_id >= len(self.session.slots):
            return
        slot = self.session.slots[slot_id]
        if slot.pipeline is None or slot.get_preview_frame() is not None:
            return
        cam = slot.camera
        if cam is not None and cam.kind == "realsense":
            QMessageBox.warning(
                self.root,
                f"Camera {slot_id + 1}",
                "RealSense opened but no image arrived.\n\n"
                "Close Intel RealSense Viewer, use USB 3, pick 1280x720@30 bgr8, "
                "then Start preview again.",
            )
            return
        if cam is not None and cam.device_tag == "elgato":
            QMessageBox.warning(
                self.root,
                f"Camera {slot_id + 1}",
                "Elgato opened but no image yet.\n\n"
                "Use 1920x1080@120 mjpg (not bgr8), confirm HDMI is on, "
                "close Elgato 4K Capture Utility, then Start preview again.",
            )
            return
        QMessageBox.warning(
            self.root,
            f"Camera {slot_id + 1}",
            "Opened, but no image yet.\nClose other camera apps, check the webcam, "
            "then Start preview again.",
        )

    def stop_all_previews(self) -> None:
        if self.session.is_recording:
            QMessageBox.warning(self.root, "Recording", "Stop recording first.")
            return
        if self.busy:
            request_preview_cancel()
            self.set_status("Stopping camera open…")
            return
        self.session.stop_previews()
        for card in self.cards:
            show_text(card.preview, "Preview stopped")
        self.set_status("All previews stopped.")
        self.refresh_record_gate()

    # ── record gate + tiles ──────────────────────────────────────────────

    def _armed_live_ready(self) -> tuple[bool, str]:
        armed = [s for s in self.session.slots if s.armed]
        if not armed:
            return False, "Arm at least one camera on Setup (Include when recording)."
        waiting = []
        for s in armed:
            if s.pipeline is None:
                waiting.append(f"Camera {s.slot_id + 1} (start preview)")
                continue
            if s.get_preview_frame() is None:
                waiting.append(f"Camera {s.slot_id + 1} (wait for live picture)")
        if waiting:
            return False, "Need live preview before Record: " + "; ".join(waiting)
        return True, f"Ready to record {len(armed)} camera(s)."

    def _elgato_live_lines(self) -> list[str]:
        lines: list[str] = []
        for slot in self.session.slots:
            if not slot.armed or slot.pipeline is None:
                continue
            src = slot.pipeline.source
            if getattr(src, "device_tag", "") != "elgato":
                continue
            measured = float(getattr(src, "actual_fps", 0) or 0)
            requested = int(
                getattr(src, "requested_fps", 0)
                or getattr(src, "target_fps", 0)
                or 0
            )
            stamp = int(getattr(src, "target_fps", 0) or 0)
            if measured < 1:
                continue
            line = (
                f"{slot.prefix}: requested {requested} fps, delivering ~{measured:.0f}"
            )
            if requested >= settings.high_rate_fps and measured < requested * 0.85:
                line += (
                    f" ({capture_not_120_status(requested, measured, stamp)})"
                )
            lines.append(line)
        return lines

    def _prepare_high_rate_solo(self) -> bool:
        """Refuse two 1080p@≥90 takes. Allow one 120 + @30/@60 companions."""
        armed = [s for s in self.session.slots if s.armed]
        if too_many_1080p120([s.mode for s in armed]):
            high = [s.prefix for s in armed if is_fhd_high_rate(s.mode)]
            QMessageBox.critical(
                self.root,
                "Too many 1080p@120 cameras",
                "Only one 1920x1080@90+ camera per Record.\n"
                f"Currently: {', '.join(high)}.\n\n"
                "Keep Elgato (or fake) 1080p120, and set the others to @30 or @60.\n"
                "Webcam + fake 1080p120 together drops frames.",
            )
            return False
        return True

    # The automatic Record check: the armed cameras and their live preview, then 2 camera rules. Only one 1920x1080 camera
    # at 90 fps or more per take (red, Record off). An Elgato that asked for 90 fps or more but delivers less than 85 %
    # of it, because the HDMI signal is not 1080p120 (amber, Record stays on).
    def refresh_record_gate(self) -> None:
        if self.busy or self.session.is_recording:
            return
        ok, tip = self._armed_live_ready()
        fg = MUTED
        armed = [s for s in self.session.slots if s.armed]
        if too_many_1080p120([s.mode for s in armed]):
            high = [s.prefix for s in armed if is_fhd_high_rate(s.mode)]
            ok, fg = False, RED
            tip = (
                f"Too many 1080p@120 cameras ({', '.join(high)}): only one 1920x1080 camera at 90 fps or more can record.\n"
                "Set the others to @30 or @60 on Setup."
            )
        elif ok and (low := self._elgato_not_120_lines()):
            fg = AMBER
            tip = "\n".join([tip, *low])
        self._set_record_tip(tip, fg)
        self.record_btn.setEnabled(ok)

    def _elgato_not_120_lines(self) -> list[str]:
        lines: list[str] = []
        for slot in self.session.slots:
            src = slot.pipeline.source if slot.armed and slot.pipeline is not None else None
            if getattr(src, "device_tag", "") != "elgato":
                continue
            measured = float(getattr(src, "actual_fps", 0) or 0)
            requested = int(getattr(src, "requested_fps", 0) or getattr(src, "target_fps", 0) or 0)
            if measured >= 1 and requested >= settings.high_rate_fps and measured < requested * 0.85:
                lines.append(f"{slot.prefix} delivers ~{measured:.0f} fps, not {requested}: set the HDMI source to 1080p120")
        return lines

    def _rebuild_record_tiles(self) -> None:
        while self.record_grid_layout.count():
            item = self.record_grid_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._record_tiles = []
        slots = self.session.slots
        cols = 2 if len(slots) > 1 else 1
        # QGridLayout keeps its old rows. An old row with stretch takes height when it is empty.
        for row in range(self.record_grid_layout.rowCount()):
            self.record_grid_layout.setRowStretch(row, 0)
        for col in range(cols):
            self.record_grid_layout.setColumnStretch(col, 1)
        for index, slot in enumerate(slots):
            tile = RecordTile(self.record_grid)
            tile.set_title(f"Camera {slot.slot_id + 1}")
            self.record_grid_layout.addWidget(tile, index // cols, index % cols)
            self.record_grid_layout.setRowStretch(index // cols, 1)
            self._record_tiles.append(tile)
        self._record_tile_frames = [None] * len(self._record_tiles)
        self._show_record_names()
        self._tick_record_status()

    # The header badge and detail, and the Queues, Camera and Last take groups of each Record tile (Pipeline.record_status),
    # at each full tick. A widget changes only when its value changes.
    def _tick_record_status(self) -> None:
        if len(self._record_tiles) != len(self.session.slots):
            return
        for slot, tile in zip(self.session.slots, self._record_tiles, strict=False):
            pipeline = slot.pipeline
            queues: list[tuple[str, float | None, str, str]] = []
            # The queues that the camera does not use, with the gray text of each. With no preview, each queue shows "—".
            unused: dict[str, str] = {}
            if pipeline is None:
                phase, text = "preview_off", "Start the preview on the Setup tab"
            else:
                phase, text, queues = pipeline.record_status()
                if phase in _TAKE_RESULTS and slot.slot_id in self._take_names:
                    wanted_codec = str(getattr(pipeline.processor, "codec", "") or "")
                    self._last_takes[slot.slot_id] = (self._take_names[slot.slot_id], phase, pipeline.last_report, wanted_codec)
                # The header shows the camera now: Ready also after a save or a Discard.
                if phase in {"", "saved", "saved_dropped", "discarded"}:
                    phase, text = ("ready", "Press Record to start") if slot.armed else ("not_armed", "This camera does not record")
                unused = dict.fromkeys(QUEUE_NAMES, "not used by this camera")
                cam = slot.camera
                if cam is not None and cam.kind == "realsense" and (slot.record_bag or pipeline.active_bag_path is not None):
                    unused[".db3 queue"] = "the SDK writes the .db3: no count"
            tile.show_state(_RECORD_BADGES[phase], text)
            tile.show_queues({name: (fill, queued, dropped) for name, fill, queued, dropped in queues}, unused)
            tile.show_camera(camera_values(slot, pipeline.source) if pipeline is not None else None)
            self._show_last_take(tile, self._last_takes.get(slot.slot_id))

    # The Last take group of a tile: the take name and its result, and the values of its report. A problem value is amber:
    # an MPEG-4 file when the Recording settings asked for another codec, dropped frames, missing frames (the gaps in the
    # frame numbers that reached the MP4 writer), slow encodes, and a needed fps fix that did not happen.
    @staticmethod
    def _show_last_take(tile: RecordTile, take: tuple[str, str, dict, str] | None) -> None:
        if take is None:
            tile.show_last_take("Last take", None, "no take yet", [("—", False)] * len(LAST_TAKE_NAMES))
            return
        name, phase, report, wanted_codec = take
        summary = "files in _discarded" if phase == "discarded" else ""
        if not report or "error" in report:
            tile.show_last_take(f"Last take {name}", _TAKE_RESULTS[phase], summary, [("—", False)] * len(LAST_TAKE_NAMES))
            return
        read = int(report.get("frames_read_by_camera") or 0)
        encoded = int(report.get("frames_processed") or 0)
        written = int(report.get("frames_written") or 0)
        dropped = sum(int(report.get(key) or 0) for key in DROP_KEYS)
        missing = sum(max(int(got) - int(expected), 0) for expected, got in report.get("sequence_gaps") or [])
        slow = int(report.get("slow_encodes") or 0)
        codec = str(report.get("codec") or "")
        if report.get("fps_corrected"):
            fix = f"done: {report.get('container_fps')} fps"
        elif report.get("fps_mismatch"):
            fix = f"needed: {report.get('suggested_container_fps')} fps"
        else:
            fix = "not needed"
        rows = [
            (codec or "—", "mp4v" in codec and wanted_codec != "mp4v"),
            (str(read), False),
            (str(encoded), False),
            (str(written), False),
            (str(dropped), dropped > 0),
            (str(missing) if missing else "none", missing > 0),
            (f"{slow} of {encoded}", slow > 0),
            (fix, bool(report.get("fps_mismatch")) and not report.get("fps_corrected")),
        ]
        tile.show_last_take(f"Last take {name}", _TAKE_RESULTS[phase], summary, rows)

    # A tile is drawn only for a new frame or a new video size. The whole frame fits in the video box (no crop).
    def _tick_record_tiles(self) -> None:
        if len(self._record_tiles) != len(self.session.slots):
            return
        for index, (slot, tile) in enumerate(zip(self.session.slots, self._record_tiles, strict=False)):
            frame_bgr = slot.get_preview_frame()
            if frame_bgr is None:
                continue
            tw, th = tile.video_size()
            if tw < settings.min_tile_px or th < settings.min_tile_px:
                continue
            drawn = self._record_tile_frames[index]
            if drawn is not None and drawn[0] is frame_bgr and drawn[1] == (tw, th) and tile.has_frame():
                continue
            self._record_tile_frames[index] = (frame_bgr, (tw, th))
            src = slot.pipeline.source if slot.pipeline else None
            depth = slot.get_depth_preview_frame()
            try:
                if depth is not None and getattr(src, "device_tag", "") == "realsense":
                    half = max(tw // 2, 1)
                    left = bgr_to_rgb_fit(frame_bgr, half, th)
                    right = bgr_to_rgb_fit(depth, max(tw - half, 1), th)
                    if left.shape[0] != right.shape[0] or left.ndim != right.ndim:
                        rgb = bgr_to_rgb_fit(frame_bgr, tw, th)
                    else:
                        rgb = np.concatenate([left, right], axis=1)
                else:
                    rgb = bgr_to_rgb_fit(frame_bgr, tw, th)
            except Exception:
                logger.exception("record tile draw failed")
                continue
            tile.show_frame(rgb)

    # ── recording ────────────────────────────────────────────────────────

    def _set_busy(self, *, busy: bool, recording: bool = False) -> None:
        self.busy = busy
        for card in self.cards:
            card.set_locked(locked=busy or recording)
            # After unlock, force checkbox to match slot intent (never silently uncheck).
            if not busy and not recording:
                card.restore_bag_checkbox()
        enabled = not (busy or recording)
        self._refresh_recording_apply(blocked=busy or recording)
        for btn in (
            self.refresh_btn,
            self.add_btn,
            self.start_all_btn,
        ):
            btn.setEnabled(enabled)
        # Stop stays available while a preview is opening so it can cancel.
        self.stop_all_btn.setEnabled(not recording)
        self.out_entry.setEnabled(enabled)
        for widget in (self.sentence_entry, self.sentence_minus_btn, self.sentence_plus_btn):
            widget.setEnabled(enabled)
        if recording:
            self.record_btn.setEnabled(False)
            self.stop_record_btn.setEnabled(not busy)
            self.discard_btn.setEnabled(not busy)
        elif busy:
            self.record_btn.setEnabled(False)
            self.stop_record_btn.setEnabled(False)
            self.discard_btn.setEnabled(False)
        else:
            self.stop_record_btn.setEnabled(False)
            self.discard_btn.setEnabled(bool(self.session.last_take_stems))
            self.refresh_record_gate()

    def _capture_bag_intent(self) -> dict[int, bool]:
        """Read bag checkboxes: RealSense SDK .db3/.bag or Elgato ROS2 *_color."""
        intent: dict[int, bool] = {}
        for card in self.cards:
            slot = self.session.slots[card.slot_id]
            want = bool(card.bag_check.isChecked())
            cam = slot.camera
            if cam is None:
                want = False
            elif cam.kind == "realsense" or cam.device_tag == "elgato":
                pass  # keep checkbox
            else:
                want = False
            intent[card.slot_id] = want
            slot.record_bag = want
        self.session.bag_intent = dict(intent)
        return intent

    # The MP4 files of the sentence number in the save folder: the names that start with "<number>-<prefix>_" for an armed
    # camera. Empty without a sentence number. A discarded take is in "<save folder>_discarded", so it does not count.
    def _takes_of_sentence(self) -> list[str]:
        number = settings.sentence_number
        folder = self.session.out_dir
        starts = tuple(f"{number}-{s.prefix}_" for s in self.session.slots if s.armed)
        if number is None or not starts or not folder.is_dir():
            return []
        return sorted(p.name for p in folder.iterdir() if p.suffix.lower() == ".mp4" and p.name.startswith(starts))

    # Record of a sentence that already has a take: the question. No is the default button, so Enter does not record.
    def _confirm_repeat(self, files: list[str]) -> bool:
        number = settings.sentence_number
        listed = "\n".join(files[: settings.max_listed_files])
        if len(files) > settings.max_listed_files:
            listed += f"\n…and {len(files) - settings.max_listed_files} more"
        answer = QMessageBox.question(
            self.root,
            "Sentence already recorded",
            f"Sentence {number} already has a take in this topic:\n{listed}\n\nRecord sentence {number} again?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def start_recording(self) -> None:
        if self.busy or self.session.is_recording:
            return
        ok, tip = self._armed_live_ready()
        if not ok:
            QMessageBox.information(self.root, "Not ready", tip)
            return
        if not self._prepare_high_rate_solo():
            return
        try:
            self._sync_all()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.root, "Recording", str(exc))
            return
        repeats = self._takes_of_sentence()
        if repeats and not self._confirm_repeat(repeats):
            self.set_status(f"Record cancelled: sentence {settings.sentence_number} already has a take.")
            return

        # Capture checkbox state BEFORE busy/lock — this is what Record will use.
        bag_intent = self._capture_bag_intent()
        rs_bag = []
        elgato_bag = []
        for i, want in bag_intent.items():
            if not want or not self.session.slots[i].armed:
                continue
            cam = self.session.slots[i].camera
            prefix = self.session.slots[i].prefix
            if cam and cam.kind == "realsense":
                rs_bag.append(prefix)
            elif cam and cam.device_tag == "elgato":
                elgato_bag.append(prefix)
        if rs_bag or elgato_bag:
            bits = []
            if rs_bag:
                bits.append(f"RealSense .db3/.bag: {', '.join(rs_bag)}")
            if elgato_bag:
                bits.append(f"Elgato ROS2 *_color: {', '.join(elgato_bag)}")
            self.set_status("\n".join(["Recording with:", *bits]))

        armed = [s for s in self.session.slots if s.armed]
        heavy = [
            s
            for s in armed
            if s.mode and s.mode.width * s.mode.height * s.mode.fps >= 1920 * 1080 * 60
        ]
        if len(armed) >= 2 and heavy:  # noqa: PLR2004
            self.set_status(
                "High-rate multi-cam — encode will finish every queued frame on Stop."
            )

        self._set_busy(busy=True)
        # The take names are set only when the start succeeds, so a failed start does not change the Last take group.
        self._take_names = {}
        # Re-apply after lock so nothing in set_locked can drop the flag.
        for s in self.session.slots:
            s.record_bag = bag_intent.get(s.slot_id, False)
        self.set_status("Starting recording…")

        def worker() -> None:
            paths: list[Path] = []
            error: str | None = None
            try:
                paths = self.session.start_recording_armed(bag_intent=bag_intent)
            except Exception as exc:
                logger.exception("record start failed")
                error = str(exc)
            call_in_ui(lambda: self._record_started(paths, error))

        threading.Thread(target=worker, name="app-record-start", daemon=True).start()

    def _record_started(self, paths: list[Path], error: str | None) -> None:
        if error:
            self._set_busy(busy=False)
            for card in self.cards:
                card.restore_bag_checkbox()
            self.set_status("Recording did not start.")
            QMessageBox.critical(self.root, "Recording", error)
            return
        self._set_busy(busy=False, recording=True)
        self._take_names = {s.slot_id: self.session.file_prefix(s) for s in self.session.slots if s.armed}
        self._sentence_advanced_from = None
        self._record_t0 = time.monotonic()
        self._show_record_time(fg=RED)
        n = max(1, len(paths))
        extra = self._elgato_live_lines()
        tip = f"Recording {n} camera(s)…"
        if extra:
            tip = "\n".join([tip, *extra])
        self._set_record_tip(tip)
        bags = [
            s
            for s in self.session.slots
            if s.armed and self.session.bag_intent.get(s.slot_id)
        ]
        if bags:
            bits = []
            for s in bags:
                if s.camera and s.camera.kind == "realsense":
                    bits.append(f"{s.prefix} (.db3/.bag)")
                elif s.camera and s.camera.device_tag == "elgato":
                    bits.append(f"{s.prefix} (*_color ROS2)")
                else:
                    bits.append(s.prefix)
            self.set_status(
                f"Recording — bag ON for {', '.join(bits)}.\nPress Stop when finished."
            )
        else:
            self.set_status("Recording — press Stop when finished.")
        self.notebook.setCurrentWidget(self.record_page)

    def stop_recording(self) -> None:
        # Always allow Stop while a take is active — even if busy from a
        # hung start — otherwise the button appears to do nothing.
        if self._stopping:
            return
        if not self.session.is_recording:
            if self.busy:
                self._set_busy(busy=False)
            self.set_status("Not recording.")
            return

        self._stopping = True
        # The take ends at Stop: the length stops counting and stays in gray until the next Record.
        self._show_record_time(fg=MUTED)
        self._record_t0 = None
        self._set_busy(busy=True, recording=True)
        self._set_record_tip("Stopping… saving files (please wait a moment).")
        self.set_status("Stopping recording…")

        def worker() -> None:
            reports: dict = {}
            error: str | None = None
            try:
                reports = self.session.stop_recording_armed()
            except Exception as exc:
                logger.exception("record stop failed")
                error = str(exc)
            call_in_ui(lambda: self._record_stopped(reports, error))

        threading.Thread(target=worker, name="app-record-stop", daemon=True).start()

    def _record_stopped(
        self, reports: dict[str, dict], error: str | None = None
    ) -> None:
        self._stopping = False
        self.last_reports = reports
        self._set_busy(busy=False)
        for card in self.cards:
            card.restore_bag_checkbox()
        if error:
            self.set_status(f"Stop failed: {error}")
            QMessageBox.critical(self.root, "Stop recording", error)
            self.refresh_record_gate()
            return

        valid = [r for r in reports.values() if "error" not in r]
        ok = bool(valid) and all(r.get("no_frame_drops") for r in valid)
        bag_ok = [
            (prefix, r)
            for prefix, r in reports.items()
            if r.get("bag_recorded")
        ]
        bag_missing = []
        for prefix, r in reports.items():
            if "error" in r:
                continue
            slot_id = next(
                (s.slot_id for s in self.session.slots if s.prefix == prefix), -1
            )
            if not self.session.bag_intent.get(slot_id, False):
                continue
            if not bag_file_missing(r):
                continue
            bag_missing.append(prefix)
        status = (
            "Saved cleanly — no frame drops."
            if ok
            else "Saved.\nCheck Last report if something looks off."
        )
        hdmi = [r for r in valid if r.get("hdmi_not_120hz")]
        if hdmi:
            bits = []
            for report in hdmi:
                req = int(report.get("requested_fps") or 0)
                meas = float(report.get("measured_fps") or 0)
                stamp = report.get("container_fps")
                bits.append(capture_not_120_status(req, meas, stamp))
            status += "".join(f"\n{bit}." for bit in bits)
        if any(r.get("r7_120_ok") for r in valid):
            status += "\nElgato ~120 with no software drops."
        if bag_ok:
            status += f"\n.bag saved: {', '.join(p for p, _ in bag_ok)}."
        bag_drops = [
            (prefix, int(r.get("bag_dropped") or 0))
            for prefix, r in reports.items()
            if int(r.get("bag_dropped") or 0) > 0
        ]
        if bag_drops:
            status += (
                "\nElgato ROS2 bag queue dropped frames: "
                + ", ".join(f"{p} x{n}" for p, n in bag_drops)
                + " (MP4 path separate)."
            )
        # A successful save: each camera of the take has a report with no error, frames, and its MP4 file, and no
        # checked .bag is missing. Then the sentence number goes up by 1 (a take with frame drops counts as saved).
        saved_ok = (
            bool(reports)
            and not bag_missing
            and all(
                "error" not in r and int(r.get("frames_read_by_camera") or 0) > 0 and Path(str(r.get("output_path") or "")).is_file()
                for r in reports.values()
            )
        )
        self._sentence_advanced_from = None
        if saved_ok and settings.sentence_number is not None:
            self._sentence_advanced_from = settings.sentence_number
            self.sentence_entry.setText(str(settings.sentence_number + 1))
        self.set_status(status)
        self._set_record_tip("Recording stopped.\nArm cameras and start previews to record again.")
        if bag_missing:
            QMessageBox.critical(
                self.root,
                "RealSense .bag missing",
                "MP4 was saved, but .bag was checked and not written for:\n"
                + ", ".join(bag_missing)
                + "\n\nClose RealSense Viewer, use USB 3, keep .bag checked, Record again.",
            )

        no_capture = []
        # Only cameras that actually participated in THIS stop (reports keys).
        # Empty `{}` for unarmed slots used to false-trigger "0 frames" on RealSense
        # when only Elgato was armed.
        for prefix, report in reports.items():
            if "error" in report:
                continue
            if int(report.get("frames_read_by_camera") or 0) != 0:
                continue
            slot = next((s for s in self.session.slots if s.prefix == prefix), None)
            if slot is None:
                no_capture.append(f"prefix={prefix!r}")
                continue
            cam = slot.camera
            cam_label = getattr(cam, "name", None) or "unassigned"
            no_capture.append(
                f"Camera {slot.slot_id + 1}, prefix={slot.prefix!r}, {cam_label}"
            )
        if no_capture:
            QMessageBox.critical(
                self.root,
                "No frames captured",
                no_frames_captured_message(
                    no_capture, str(self.session.out_dir), BUILD_ID
                ),
            )

        mismatched = [
            (slot, reports.get(slot.prefix, {}))
            for slot in self.session.slots
            if reports.get(slot.prefix, {}).get("fps_mismatch")
            and not reports.get(slot.prefix, {}).get("hdmi_not_120hz")
            and int(reports.get(slot.prefix, {}).get("frames_read_by_camera") or 0) > 0
        ]
        # Auto-fix remaining mismatches (Elgato already auto-fixed in pipeline).
        if mismatched:
            details = "\n".join(
                f"• {slot.prefix}: requested {report.get('requested_fps', report.get('target_fps'))} fps, "
                f"delivered ~{float(report.get('measured_fps') or 0):.0f} fps "
                f"(file stamped {report.get('container_fps')} fps)"
                for slot, report in mismatched
            )
            self.set_status("Fixing playback timing for mismatched cameras…")
            self._convert_mismatched_async(mismatched)
            QMessageBox.information(
                self.root,
                "Playback timing",
                f"{details}\n\n"
                "Playback speed was auto-fixed to match real time.\n"
                "For true 120fps on Elgato: set the HDMI source itself to 1080p120.",
            )

        if not ok:
            drop_notes = []
            for slot in self.session.slots:
                report = reports.get(slot.prefix) or {}
                if report.get("no_frame_drops", True):
                    continue
                if report.get("hdmi_not_120hz"):
                    continue
                if int(report.get("frames_read_by_camera") or 0) == 0:
                    continue
                drop_notes.append(
                    f"{slot.prefix}: wrote {report.get('frames_written')} of "
                    f"{report.get('frames_read_by_camera')} frames "
                    f"(requested {report.get('requested_fps')}, "
                    f"measured ~{float(report.get('measured_fps') or 0):.0f})"
                )
            if drop_notes:
                QMessageBox.warning(
                    self.root,
                    "Some frames were skipped",
                    "Encode could not keep up (read ≠ written) on:\n\n"
                    + "\n".join(drop_notes)
                    + "\n\nHDMI ~60 is not this error.\nKeep companions at @30/@60; "
                    "only one 1080p@120 (Elgato) per take.",
                )

        saved: list[Path] = []
        for report in reports.values():
            raw = report.get("output_path")
            if not raw:
                continue
            path = Path(str(raw))
            if path.is_file() and path.suffix.lower() in {".mp4", ".avi", ".mkv"}:
                saved.append(path)
        if saved:
            show_review_prompt(
                self.root,
                saved,
                on_review=self.show_library,
                review_label="Open in Library",
            )

    # Discard take. During Record: a fast stop (no MP4 drain, no .db3 drain, no fps fix), then the files of the take move
    # to "<save folder>_discarded". After a save: only the move. The sentence number goes back to the number of the take.
    def discard_take(self) -> None:
        if self._stopping:
            return
        recording = self.session.is_recording
        if not recording and (self.busy or not self.session.last_take_stems):
            return
        self._stopping = True
        if recording:
            self._show_record_time(fg=MUTED)
            self._record_t0 = None
        self._set_busy(busy=True, recording=recording)
        self._set_record_tip("Discarding the take…")
        self.set_status("Discarding the take…")

        def worker() -> None:
            moved: list[str] = []
            error: str | None = None
            try:
                if recording:
                    self.session.stop_recording_armed(discard=True)
                moved = self.session.discard_last_take()
            except Exception as exc:
                logger.exception("discard take failed")
                error = str(exc)
            call_in_ui(lambda: self._take_discarded(moved, error))

        threading.Thread(target=worker, name="app-discard", daemon=True).start()

    def _take_discarded(self, moved: list[str], error: str | None) -> None:
        self._stopping = False
        self.last_reports = {}
        if self._sentence_advanced_from is not None:
            self.sentence_entry.setText(str(self._sentence_advanced_from))
            self._sentence_advanced_from = None
        self._set_busy(busy=False)
        for card in self.cards:
            card.restore_bag_checkbox()
        if error:
            self.set_status(f"Discard take failed: {error}")
            QMessageBox.critical(self.root, "Discard take", error)
            return
        folder = self.session.last_take_dir
        again = "" if settings.sentence_number is None else f"\nRecord sentence {settings.sentence_number} again."
        self.set_status(f"Take discarded: {len(moved)} item(s) moved to {folder.with_name(folder.name + '_discarded')}.{again}")
        self._set_record_tip("The take is discarded.")

    def _convert_mismatched_async(self, mismatched: list[tuple[CameraSlot, dict]]) -> None:
        self._set_busy(busy=True)
        self.set_status("Fixing playback speed in the background…")

        def worker() -> None:
            results: dict[str, bool] = {}
            for slot, _report in mismatched:
                try:
                    results[slot.prefix] = bool(
                        slot.pipeline and slot.pipeline.convert_container_fps()
                    )
                except Exception:
                    logger.exception("FPS conversion failed for %s", slot.prefix)
                    results[slot.prefix] = False
            call_in_ui(lambda: self._conversion_done(results))

        threading.Thread(target=worker, name="app-fps-convert", daemon=True).start()

    def _conversion_done(self, results: dict[str, bool]) -> None:
        for slot in self.session.slots:
            if slot.pipeline and slot.pipeline.last_report:
                self.last_reports[slot.prefix] = slot.pipeline.last_report
        self._set_busy(busy=False)
        failed = [prefix for prefix, ok in results.items() if not ok]
        if failed:
            QMessageBox.warning(
                self.root,
                "Couldn't fix all files",
                "Still using original timing for: " + ", ".join(failed),
            )
        else:
            QMessageBox.information(
                self.root,
                "Speed fixed",
                "Playback timing was updated in the background.\nFrame count unchanged.",
            )
        self.set_status("Ready.")

    def show_report(self) -> None:
        popup = QDialog(self.root)
        popup.setWindowTitle("Last recording report")
        popup.resize(720, 520)
        popup.setObjectName("reportPopup")
        popup.setStyleSheet(f"QDialog#reportPopup {{ background: {BG}; }}")
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, on=True)
        popup.setModal(False)
        column = QVBoxLayout(popup)
        column.setContentsMargins(10, 10, 10, 8)
        column.setSpacing(10)
        text = QPlainTextEdit(popup)
        text.setFont(font(("Consolas", 9)))
        text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        text.setStyleSheet(f"QPlainTextEdit {{ background: {PANEL}; color: {INK}; border: 1px solid {BORDER}; }}")
        column.addWidget(text, 1)
        controls = QHBoxLayout()
        column.addLayout(controls)
        paths = [
            (prefix, Path(str(report.get("output_path"))))
            for prefix, report in self.last_reports.items()
            if report.get("output_path")
        ]
        for prefix, path in paths:
            controls.addWidget(
                button(
                    popup,
                    f"Open {prefix}",
                    lambda p=path: self.show_library(p),
                    color=BLUE,
                )
            )
            controls.addSpacing(6)
        controls.addStretch(1)
        controls.addWidget(button(popup, "Close", popup.close, color="#475569"))
        summary = {
            prefix: {
                key: report.get(key)
                for key in (
                    "no_frame_drops",
                    "no_capture",
                    "r7_120_ok",
                    "hdmi_not_120hz",
                    "device_tag",
                    "frames_read_by_camera",
                    "frames_written",
                    "dropped_capture_frames",
                    "dropped_ffmpeg_queue",
                    "dropped_at_stop",
                    "width",
                    "height",
                    "requested_fps",
                    "target_fps",
                    "measured_fps",
                    "fps_mismatch",
                    "container_fps",
                    "bag_recorded",
                    "bag_dropped",
                    "bag_frames_written",
                    "bag_path",
                    "output_path",
                )
                if key in report
            }
            if "error" not in report
            else report
            for prefix, report in self.last_reports.items()
        }
        text.setPlainText(json.dumps(summary, indent=2) if summary else "No recording yet.")
        text.setReadOnly(True)
        popup.show()

    def open_output_folder(self) -> None:
        path = Path(self.out_entry.text()).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        try:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                QMessageBox.critical(self.root, "Open folder", f"Could not open {path}")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.root, "Open folder", str(exc))

    def _tick(self) -> None:
        if self._closing:
            return
        # The timer runs at the highest Preview fps, in equal parts of settings.ui_tick_ms.
        # A full tick (one in each settings.ui_tick_ms) also updates the status labels and the camera values.
        top_fps = max(settings.preview_elgato.fps, settings.preview_realsense.fps, settings.preview_other.fps)
        parts = max(1, math.ceil(settings.ui_tick_ms * top_fps / 1000))
        full = self._tick_count % parts == 0
        self._tick_count += 1
        page = self.notebook.currentWidget()
        # Only redraw the visible page — Setup+Record both converting HD frames
        # was freezing Tk ("Not Responding").
        if page is self.setup_page:
            for card in self.cards:
                try:
                    card.tick(full=full)
                except Exception:
                    logger.exception("preview tick failed for slot %s", getattr(card, "slot_id", "?"))
        elif page is self.record_page:
            self._tick_record_page(full=full)
        if full:
            self._refresh_preview_note()
        self._tick_timer.start(round(settings.ui_tick_ms / parts))

    # The Record tab: the tiles at each tick; the status lines, the tip and the Record button at each full tick.
    def _tick_record_page(self, *, full: bool) -> None:
        try:
            self._tick_record_tiles()
        except Exception:
            logger.exception("record preview tick failed")
        if not full:
            return
        self._show_record_time()
        self._show_record_names()
        try:
            self._tick_record_status()
        except Exception:
            logger.exception("record status tick failed")
        if self.session.is_recording:
            extra = self._elgato_live_lines()
            if extra:
                self._set_record_tip("\n".join(["Recording…", *extra]))
        elif not self.busy:
            self.refresh_record_gate()

    def _on_close(self) -> bool:
        if self.busy and self.session.is_recording:
            QMessageBox.warning(self.root, "Please wait", "Finish saving before closing.")
            return False
        if self.busy:
            request_preview_cancel()
            QMessageBox.warning(
                self.root,
                "Please wait",
                "A camera is still opening.\nStop was requested.\n"
                "Wait until the preview clears, then close.",
            )
            return False
        if self.session.is_recording and not _ask_yes_no(
            self.root, "Recording", "Stop and save, then close?"
        ):
            return False
        self._closing = True
        try:
            self.library.stop_playback()
        except Exception:
            logger.debug("Could not stop the library playback", exc_info=True)
        try:
            self.session.shutdown()
        except Exception:
            logger.exception("shutdown failed")
        with contextlib.suppress(AttributeError, RuntimeError):
            QApplication.instance().removeEventFilter(self._wheel_filter)
        return True


# the number boxes of Qt follow the number format of Windows; a Thai format gives Thai digits, so the app uses the English format
def use_english_numbers() -> None:
    QLocale.setDefault(QLocale(QLocale.Language.English, QLocale.Country.UnitedStates))


def main() -> None:
    silence_opencv()
    parser = argparse.ArgumentParser(description="POC1 Recorder — unified Setup / Record / Library")
    parser.add_argument(
        "--slots",
        type=int,
        default=None,
        help=f"Initial camera slots (>={settings.camera_slot_range[0]}); default: the Camera slots at start setting",
    )
    parser.add_argument("--out-dir", type=Path, default=None, help="Save folder; default: the last Save folder")
    args = parser.parse_args()
    # A bad settings.json does not stop the start: the app uses the defaults and names each bad key.
    settings_error = ""
    try:
        load_settings(settings.settings_path)
    except ValidationError as exc:
        settings_error = "\n".join(f"{'.'.join(map(str, error['loc'])) or 'file'}: {error['msg']}" for error in exc.errors())
        logger.warning("Bad settings file %s, the defaults are used: %s", settings.settings_path, settings_error)
    # A value on the command line comes first, then the saved setting, then the default.
    slots = args.slots if args.slots is not None else settings.camera_slots
    if slots < settings.camera_slot_range[0]:
        parser.error(f"--slots must be >= {settings.camera_slot_range[0]}")
    out_dir = args.out_dir or (Path(settings.save_folder) if settings.save_folder else settings.default_save_folder)
    app = QApplication(sys.argv[:1])
    use_english_numbers()
    ui_bridge.install()
    root = AppWindow()
    UnifiedApp(root, n_slots=slots, out_dir=out_dir, settings_path=settings.settings_path)
    root.showMaximized()
    if settings_error:
        QMessageBox.warning(
            root,
            "Settings",
            f"{settings.settings_path} has a bad value, so the app uses the default settings.\n"
            f"The next change on the Settings tab replaces the file.\n\n{settings_error}",
        )
    app.exec()


if __name__ == "__main__":
    main()
