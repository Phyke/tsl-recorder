"""The camera tile of the Record tab: a header line, the Queues, Camera and Last take groups, and the video."""

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QProgressBar, QVBoxLayout, QWidget

from recorder.theme import AMBER, BORDER, INK, MUTED, PANEL, font, image_label, label, set_label_colors, show_rgb, show_text, text_size

# The queue rows of a tile, in the order of the frames. Each tile shows all of them, so the tiles keep the same height.
QUEUE_NAMES = ("Real-time buffer", "ffmpeg queue", "MP4 queue", ".db3 queue", "Recorder queue")
# The rows of the Camera group (preview_draw.camera_values) and of the Last take group.
CAMERA_NAMES = ("Device tag", "Mode", "Camera rate", "File stamp", "Capture", "Pipe", "Preview rate", "Warning")
LAST_TAKE_NAMES = (
    "Video codec", "Frames read", "Frames encoded", "Frames in MP4", "Dropped frames", "Missing frames", "Slow encodes", "MP4 fps fix",
)

GRAY = "#64748b"
LINE = "#cbd5e1"
TAKE_INK = "#1e3a8a"
ZONE_FONT = ("Segoe UI", 7)
ZONE_BOLD = ("Segoe UI Semibold", 7)
# The space between the groups, and the left space and line of the Camera group.
GROUP_GAP = 16
GROUP_PAD = 12


def _set_text(widget: QLabel, text: str) -> None:
    if widget.text() != text:
        widget.setText(text)


# Show or hide a widget only on a change, because the status updates at each full tick.
def _set_shown(widget: QWidget, shown: bool) -> None:  # noqa: FBT001
    if widget.isHidden() == shown:
        widget.setVisible(shown)


# The text color, and bold for a problem value. A widget changes only when its look changes.
def _set_look(widget: QLabel, fg: str, *, bold: bool = False) -> None:
    look = f"{fg}|{bold}"
    if widget.property("look") == look:
        return
    widget.setProperty("look", look)
    set_label_colors(widget, fg)
    widget.setFont(font(ZONE_BOLD if bold else ZONE_FONT))


class RecordTile(QFrame):
    """One camera on the Record tab. The groups sit side by side when the tile is wide enough, else in 2 columns."""

    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setObjectName("recordTile")
        self.setStyleSheet(f"QFrame#recordTile {{ background: {PANEL}; border: 1px solid {BORDER}; }}")
        column = QVBoxLayout(self)
        column.setContentsMargins(1, 1, 1, 1)
        column.setSpacing(0)

        head = QWidget(self)
        head_row = QHBoxLayout(head)
        head_row.setContentsMargins(12, 8, 12, 8)
        head_row.setSpacing(12)
        self.title = label(head, "", fg=INK, font_spec=("Segoe UI Semibold", 10))
        self.take = label(head, "", fg=TAKE_INK, font_spec=("Segoe UI Semibold", 10))
        self.badge = label(head, "", font_spec=("Segoe UI Semibold", 8), padx=12, pady=3)
        self.detail = label(head, "", fg=INK, font_spec=("Segoe UI", 8))
        head_row.addWidget(self.title)
        head_row.addWidget(self.take)
        head_row.addWidget(self.badge)
        head_row.addWidget(self.detail, 1)
        column.addWidget(head)

        self.zone = QWidget(self)
        self.zone_grid = QGridLayout(self.zone)
        self.zone_grid.setContentsMargins(12, 0, 12, 8)
        self.zone_grid.setHorizontalSpacing(GROUP_GAP)
        self.zone_grid.setVerticalSpacing(6)
        self.queue_box = self._queue_group()
        self.camera_box = self._camera_group()
        self.last_box = self._last_group()
        column.addWidget(self.zone)

        video_box = QWidget(self)
        video_layout = QVBoxLayout(video_box)
        video_layout.setContentsMargins(4, 0, 4, 4)
        self.video = image_label(video_box, "No preview")
        video_layout.addWidget(self.video)
        column.addWidget(video_box, 1)

        self._wide: bool | None = None
        self._place_groups(wide=False)

    # ── groups ───────────────────────────────────────────────────────────

    def _queue_group(self) -> QWidget:
        box = QWidget(self.zone)
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(GROUP_PAD)
        grid.setVerticalSpacing(2)
        for col, text in enumerate(("Queue", "Fill", "In queue", "Dropped")):
            grid.addWidget(label(box, text, fg=INK, font_spec=ZONE_BOLD), 0, col)
        # Each row: the name, the fill bar, the frames in the queue, the dropped frames, and the gray text of a queue that
        # the camera does not use, across the Fill, In queue and Dropped columns.
        self._queue_rows: dict[str, tuple[QLabel, QProgressBar, QLabel, QLabel, QLabel]] = {}
        for row, name in enumerate(QUEUE_NAMES, 1):
            name_label = label(box, name, fg=INK, font_spec=ZONE_FONT)
            bar = QProgressBar(box)
            bar.setRange(0, 1000)
            bar.setTextVisible(False)
            bar.setFixedHeight(10)
            text_size(bar, chars=7)
            queued = label(box, "", fg=INK, font_spec=ZONE_FONT)
            dropped = label(box, "", fg=INK, font_spec=ZONE_FONT)
            unused = label(box, "", fg=GRAY, font_spec=ZONE_FONT, align=Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(name_label, row, 0)
            grid.addWidget(bar, row, 1, Qt.AlignmentFlag.AlignVCenter)
            grid.addWidget(queued, row, 2)
            grid.addWidget(dropped, row, 3)
            grid.addWidget(unused, row, 1, 1, 3)
            unused.hide()
            self._queue_rows[name] = (name_label, bar, queued, dropped, unused)
        metrics = name_label.fontMetrics()
        grid.setColumnMinimumWidth(0, metrics.horizontalAdvance("Real-time buffer"))
        grid.setColumnMinimumWidth(2, metrics.horizontalAdvance("4800 / 4800"))
        grid.setColumnMinimumWidth(3, metrics.horizontalAdvance("Dropped"))
        return box

    def _camera_group(self) -> QFrame:
        box = QFrame(self.zone)
        box.setObjectName("cameraGroup")
        grid = QGridLayout(box)
        self._camera_grid = grid
        grid.setHorizontalSpacing(GROUP_PAD)
        grid.setVerticalSpacing(2)
        grid.addWidget(label(box, "Camera", fg=INK, font_spec=ZONE_BOLD), 0, 0)
        self._camera_values: list[QLabel] = []
        for row, name in enumerate(CAMERA_NAMES, 1):
            grid.addWidget(label(box, name, fg=MUTED, font_spec=ZONE_FONT), row, 0)
            value = label(box, "—", fg=INK, font_spec=ZONE_FONT)
            grid.addWidget(value, row, 1)
            self._camera_values.append(value)
        grid.setColumnStretch(1, 1)
        return box

    def _last_group(self) -> QFrame:
        box = QFrame(self.zone)
        box.setObjectName("lastGroup")
        self._last_grid = QGridLayout(box)
        self._last_grid.setHorizontalSpacing(GROUP_PAD)
        self._last_grid.setVerticalSpacing(2)
        self.last_title = label(box, "Last take", fg=INK, font_spec=ZONE_BOLD)
        title_value = QWidget(box)
        title_row = QHBoxLayout(title_value)
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.last_result = label(title_value, "", font_spec=("Segoe UI Semibold", 6), padx=8, pady=1)
        self.last_summary = label(title_value, "", fg=INK, font_spec=ZONE_FONT)
        title_row.addWidget(self.last_result)
        title_row.addWidget(self.last_summary, 1)
        self._last_grid.addWidget(self.last_title, 0, 0)
        self._last_grid.addWidget(title_value, 0, 1)
        self._last_values: list[QLabel] = []
        for row, name in enumerate(LAST_TAKE_NAMES, 1):
            self._last_grid.addWidget(label(box, name, fg=INK, font_spec=ZONE_FONT), row, 0)
            value = label(box, "—", fg=INK, font_spec=ZONE_FONT)
            self._last_grid.addWidget(value, row, 1)
            self._last_values.append(value)
        self._last_grid.setColumnStretch(1, 1)
        # The width of a long usual title and value, so the group keeps its width when the take and its values change.
        self._last_grid.setColumnMinimumWidth(0, self.last_title.fontMetrics().horizontalAdvance("Last take 0000-f2"))
        self._last_grid.setColumnMinimumWidth(1, value.fontMetrics().horizontalAdvance("Saved with drops  files in _discarded"))
        return box

    # Wide: Queues, Camera and Last take side by side. Narrow: Queues over Camera, next to Last take. This runs only when
    # the tile size changes, not at each frame.
    def _place_groups(self, *, wide: bool) -> None:
        if wide == self._wide:
            return
        self._wide = wide
        grid = self.zone_grid
        top = Qt.AlignmentFlag.AlignTop
        for box in (self.queue_box, self.camera_box, self.last_box):
            grid.removeWidget(box)
        self.last_box.setStyleSheet(f"QFrame#lastGroup {{ border: 0; border-left: 1px solid {LINE}; }}")
        self._last_grid.setContentsMargins(GROUP_PAD, 0, 0, 0)
        if wide:
            grid.addWidget(self.queue_box, 0, 0, top)
            grid.addWidget(self.camera_box, 0, 1, top)
            grid.addWidget(self.last_box, 0, 2, top)
            self.camera_box.setStyleSheet(f"QFrame#cameraGroup {{ border: 0; border-left: 1px solid {LINE}; }}")
            self._camera_grid.setContentsMargins(GROUP_PAD, 0, 0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)
        else:
            grid.addWidget(self.queue_box, 0, 0, top)
            grid.addWidget(self.camera_box, 1, 0, top)
            grid.addWidget(self.last_box, 0, 1, 2, 1, top)
            self.camera_box.setStyleSheet(f"QFrame#cameraGroup {{ border: 0; border-top: 1px solid {LINE}; }}")
            self._camera_grid.setContentsMargins(0, 4, 0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        margins = self.zone_grid.contentsMargins()
        free = event.size().width() - 2 - margins.left() - margins.right()
        # The smallest Camera group for the 3-column layout: the longest name and the longest usual value.
        metrics = self._camera_values[0].fontMetrics()
        camera_min = metrics.horizontalAdvance("Preview rate") + metrics.horizontalAdvance("ffmpeg DirectShow (OBS pin)") + 3 * GROUP_PAD
        need = self.queue_box.sizeHint().width() + self.last_box.sizeHint().width() + camera_min + 2 * GROUP_GAP
        self._place_groups(wide=free >= need)

    # ── values ───────────────────────────────────────────────────────────

    def set_title(self, title: str) -> None:
        _set_text(self.title, title)

    # The start of the file names of the next take, or of the running take while Record runs.
    def show_take(self, take: str) -> None:
        _set_text(self.take, take)

    # The camera now. badge: (text, text color, background).
    def show_state(self, badge: tuple[str, str, str], detail: str) -> None:
        if self.badge.text() != badge[0]:
            self.badge.setText(badge[0])
            set_label_colors(self.badge, badge[1], badge[2], padx=12, pady=3)
        _set_text(self.detail, detail)

    # queues: name -> (fill from 0 to 1 or None for no bar, frames in the queue, dropped frames). unused: name -> the gray
    # text of a queue that the camera does not use. A queue in neither shows "—".
    def show_queues(self, queues: dict[str, tuple[float | None, str, str]], unused: dict[str, str]) -> None:
        for name, (name_label, bar, queued, dropped, gray) in self._queue_rows.items():
            used = name in queues
            _set_look(name_label, INK if used else GRAY)
            _set_shown(gray, not used)
            _set_shown(queued, used)
            _set_shown(dropped, used)
            if not used:
                _set_shown(bar, False)
                _set_text(gray, unused.get(name, "—"))
                continue
            fill, queued_text, dropped_text = queues[name]
            _set_text(queued, queued_text)
            _set_text(dropped, dropped_text)
            _set_shown(bar, fill is not None)
            if fill is None:
                continue
            bar.setValue(round(min(fill, 1.0) * 1000))
            # Green below half full, amber below 90 %, red from 90 %.
            color = "#16a34a" if fill < 0.5 else "#d97706" if fill < 0.9 else "#dc2626"  # noqa: PLR2004
            if bar.property("chunk_color") != color:
                bar.setProperty("chunk_color", color)
                bar.setStyleSheet(
                    f"QProgressBar {{ background: #e2e8f0; border: 1px solid {BORDER}; border-radius: 3px; }}"
                    f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}"
                )

    # The values of CAMERA_NAMES, or None when the camera has no preview.
    def show_camera(self, values: list[tuple[str, str]] | None) -> None:
        texts = [value for _name, value in values] if values else ["—"] * len(CAMERA_NAMES)
        for widget, text in zip(self._camera_values, texts, strict=False):
            _set_text(widget, text)

    # result: (text, text color, background) of the result badge, or None. rows: (value, problem) for each name of
    # LAST_TAKE_NAMES. A problem value is bold amber.
    def show_last_take(self, title: str, result: tuple[str, str, str] | None, summary: str, rows: list[tuple[str, bool]]) -> None:
        _set_text(self.last_title, title)
        _set_shown(self.last_result, result is not None)
        if result is not None and self.last_result.text() != result[0]:
            self.last_result.setText(result[0])
            set_label_colors(self.last_result, result[1], result[2], padx=8, pady=1)
        _set_text(self.last_summary, summary)
        for widget, (text, problem) in zip(self._last_values, rows, strict=False):
            _set_text(widget, text)
            _set_look(widget, AMBER if problem else INK, bold=problem)

    def video_size(self) -> tuple[int, int]:
        return self.video.width(), self.video.height()

    def has_frame(self) -> bool:
        return not self.video.pixmap().isNull()

    def show_frame(self, rgb: np.ndarray) -> None:
        show_rgb(self.video, rgb)

    def show_message(self, text: str) -> None:
        show_text(self.video, text)
