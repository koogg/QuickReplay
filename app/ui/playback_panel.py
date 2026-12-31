from __future__ import annotations

import threading
from bisect import bisect_right
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path

from app.ui.theme import is_light
from PySide6.QtCore import QDate, QEvent, QPointF, QRectF, QSize, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QTextCharFormat
from PySide6.QtWidgets import (
    QBoxLayout,
    QCalendarWidget,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTimeEdit,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from app.audio_probe import AudioPresence
from app.config import DeviceConfig
from app.device_manager import DeviceManager
from app.hcnetsdk import (
    HikSDK,
    NET_DVR_PLAYFAST,
    NET_DVR_PLAYSLOW,
    NET_DVR_PLAYNORMAL,
    NET_DVR_PLAYPAUSE,
    NET_DVR_PLAYRESTART,
    RecordSegment,
)

from app.ui.timeline import TimelineWidget
from app.ui.export_dialog import ExportDialog
from app.ui.export_center import ExportCenter
from app.permissions import Level
from app.sdk_errors import PlaybackStopError
from app.ui.icons import icon
from app.ui.video_surface import VideoSurface
from app.ui.channel_picker import ChannelPicker


class PlaybackChannelDelegate(QStyledItemDelegate):
    """Make the check state visible independently of cursor and keyboard focus."""

    def sizeHint(self, option, index):
        return QSize(0, max(36, option.fontMetrics.height() + 16))

    def paint(self, painter, option, index) -> None:
        checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked.value
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(option.state & QStyle.StateFlag.State_HasFocus)
        row = QRectF(option.rect).adjusted(3, 2, -3, -2)
        box = QRectF(row.left() + 9, row.center().y() - 9, 18, 18)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if checked or hovered or focused:
            border = "#83b7ff" if focused else "#335c92" if checked else "#34455a"
            painter.setPen(QColor(border))
            painter.setBrush(QColor("#193558" if checked else "#1a2533"))
            painter.drawRoundedRect(row, 5, 5)

        painter.setPen(QColor("#6eafff" if checked else "#879bb3"))
        painter.setBrush(QColor("#2563c9" if checked else "#141d27"))
        painter.drawRoundedRect(box, 4, 4)
        if checked:
            mark = QPainterPath(box.topLeft() + QPointF(4, 9))
            mark.lineTo(box.topLeft() + QPointF(7.5, 12.5))
            mark.lineTo(box.topLeft() + QPointF(14, 5.5))
            pen = QPen(QColor("#ffffff"), 2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPath(mark)

        text_rect = row.adjusted(37, 0, -10, 0)
        text = option.fontMetrics.elidedText(index.data(), Qt.TextElideMode.ElideRight, int(text_rect.width()))
        painter.setFont(option.font)
        painter.setPen(QColor("#f3f8ff" if checked else "#102a43" if is_light() and not (hovered or focused) else "#d5deea"))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if option.rect.contains(event.position().toPoint()):
                checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked.value
                state = Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
                return model.setData(index, state.value, Qt.ItemDataRole.CheckStateRole)
        return super().editorEvent(event, model, option, index)


class RecordingCalendar(QCalendarWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.recorded_dates: set[date] = set()
        weekend = QTextCharFormat()
        weekend.setForeground(QColor("#a7b7cb"))
        for day in (Qt.DayOfWeek.Saturday, Qt.DayOfWeek.Sunday):
            self.setWeekdayTextFormat(day, weekend)
        for name, label in (("qt_calendar_prevmonth", "‹"), ("qt_calendar_nextmonth", "›")):
            button = self.findChild(QToolButton, name)
            if button:
                button.setIcon(type(button.icon())())
                button.setText(label)
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)

    def set_recorded_dates(self, dates: set[date]) -> None:
        self.recorded_dates = dates
        self.updateCells()

    def paintCell(self, painter, rect, day) -> None:
        super().paintCell(painter, rect, day)
        if day.toPython() in self.recorded_dates:
            painter.save()
            color = "#e6f2ff" if day == self.selectedDate() else "#58a6ff"
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(rect.right() - 5, rect.top() + 5), 2, 2)
            painter.restore()


def _merged_ranges(segments, start, end):
    """Clip and coalesce sorted intervals. Never bridge gaps between recordings."""
    ranges = []
    for seg in segments:
        first, last = max(start, seg.start_time), min(end, seg.stop_time)
        if first >= last:
            continue
        if ranges and first <= ranges[-1][1]:
            ranges[-1] = ranges[-1][0], max(last, ranges[-1][1])
        else:
            ranges.append((first, last))
    return ranges


@dataclass
class _PlaybackResume:
    camera: tuple[str, int, int]
    position: datetime
    end: datetime
    speed: float
    paused: bool
    attempts: int = 0


@dataclass
class _PlaybackStream:
    camera: tuple[str, int, int]
    start: datetime
    end: datetime
    cancelled: threading.Event = field(default_factory=threading.Event)
    handle: int = -1
    drift_count: int = 0
    sample: tuple[int, float, datetime] | None = None
    compared_at: float = 0.0
    clock_wait_since: float | None = None
    starting: Future | None = None


class PlaybackTile(QWidget):
    double_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.channel: tuple[str, int] | None = None
        self.handle = -1
        self.retry_due: float | None = None
        self.retry_attempts = 0
        self.corrected_at = float("-inf")
        self.healthy_since = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.caption = QLabel()
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setObjectName("PlaybackCaption")
        self.caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.caption)
        self.stage = QStackedWidget()
        self.placeholder = QLabel()
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.placeholder.setTextFormat(Qt.TextFormat.PlainText)
        self.placeholder.setObjectName("PlaybackPlaceholder")
        self.surface = VideoSurface()
        self.surface.double_clicked.connect(self.double_clicked)
        self.stage.addWidget(self.placeholder)
        self.stage.addWidget(self.surface)
        layout.addWidget(self.stage, 1)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            self.double_clicked.emit()
        else:
            super().mouseDoubleClickEvent(event)


@dataclass
class _MonthEntry:
    days: set[date]
    through: date
    updated: float
    full_scan: float

    def fresh(self, today, month_end, now):
        return (self.through == min(today, month_end) and now - self.full_scan < 1800
                and (month_end < today or now - self.updated < 120))


class PlaybackPanel(QWidget):
    """Playback search, timeline scrubbing, and MP4 export workspace."""

    log_emitted = Signal(str, str)
    fullscreen_requested = Signal()
    live_requested = Signal()
    _search_finished = Signal(str, object, object, object, str)
    _playback_finished = Signal(object, object, object)
    RETRY_DELAYS = (1, 3, 6)
    MAX_CHANNELS = 9
    DAY_CACHE_TTL = 20.0
    HISTORY_CACHE_TTL = 900.0

    def __init__(
        self,
        sdk: HikSDK,
        device_manager: DeviceManager,
        export_dir: Path,
        capture_dir: Path,
        parent=None,
    ):
        super().__init__(parent)
        self.sdk = sdk
        self.download_workers = 2
        self.split_minutes = 0
        self.device_manager = device_manager
        self.export_dir = export_dir
        self.capture_dir = capture_dir

        self._segments: list[RecordSegment] = []
        self._segments_dirty = False
        self._is_paused = False
        self._active_play_start: datetime | None = None
        self._active_play_end: datetime | None = None
        self._current_time: datetime | None = None
        self._speed = 1
        self._active = False
        self._selected_device: str | None = None
        self._selected_channel: int | None = None
        self._playback_channels: tuple[tuple[str, int], ...] = ()
        self._day_by_channel = {}
        self._day_errors = {}
        self._channel_ranges = {}
        self._seek_ranges = []
        self._group_query = False
        self._gap_tiles = set()
        self._next_group_clock = 0.0
        self._unavailable_day_channels: dict[tuple[str, int], str] = {}
        self.aspect_mode = "original"
        self._checked_clocks = set()
        self._clock_retry = QTimer(self, interval=1000, singleShot=True)
        self._clock_retry.timeout.connect(self._check_clocks)
        self._clock_attempts = {}
        self._clock_alerts = {}
        self.device_manager.clock_finished.connect(self._clock_result)
        self._devices: dict[str, DeviceConfig] = {}
        self._device_ids: tuple[str, ...] = ()
        self._camera_models: dict[str, tuple[int, tuple[tuple[int, str, str, bool], ...]]] = {}
        self._desired_query: tuple | None = None
        self._desired_month: tuple | None = None
        self._inflight: dict[str, threading.Event] = {}
        self._search_jobs = {}
        self._queued_searches = {}
        self._running_days = {}
        self._poll_generation = 0
        self._status_devices = ThreadPoolExecutor(self.MAX_CHANNELS, thread_name_prefix="playback-recorder")
        self._search_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="recordings")
        self._closing = False
        self._month_cache = OrderedDict()
        self._day_cache = OrderedDict()
        self._pending_day_cache: list[RecordSegment] | None = None
        self._result_query: tuple | None = None
        self._single_view = False
        self._grid_key: tuple | None = None
        self._tile_start_time: datetime | None = None
        self._resume: _PlaybackResume | None = None
        self._restore: _PlaybackResume | None = None
        self._user_stopped = False
        self._tile_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="playback-tile")
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recording-playback")
        self._open_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="playback-open")
        self._retire_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="playback-close")
        self._retiring = {}  # coordinator only, one fence per native surface
        # Each tile's close, retry and open are ordered by the retirement
        # fence and request.starting. Keys are never accessed as Qt widgets here.
        self._failed_stops = {}
        self._streams: dict[PlaybackTile, _PlaybackStream] = {}
        self._export_holds = {}
        self._poll_pending: set[str] = set()
        self._seek_pending: threading.Event | None = None
        self._control_pending = None
        self._sound_devices: set[str] = set()
        self._wanted_audio = None
        self._listening = None  # Only the serialized playback executor changes this.
        self._audio_revision = 0
        self._audio_check = None
        self._audio_timer = QTimer(self)
        self._audio_timer.setSingleShot(True)
        self._audio_timer.setInterval(3000)
        self._audio_timer.timeout.connect(self._finish_audio_check)
        self._audio_pending = False

        self._build_ui()
        self.level = Level.ADMIN
        self.exports = ExportCenter(device_manager, self.window())
        self.channel_guard = None
        self.exports.export_directory = lambda: self.export_dir
        self.exports.log_emitted.connect(self.log_emitted)
        self.exports.saved.connect(self._remember_export)
        self._search_finished.connect(self._on_search_finished)
        self._playback_finished.connect(self._on_playback_finished, Qt.ConnectionType.QueuedConnection)
        self._day_timer = QTimer(self)
        self._day_timer.setSingleShot(True)
        self._day_timer.timeout.connect(self._start_day_query)
        self._group_timer = QTimer(self, interval=75, singleShot=True)
        self._group_timer.timeout.connect(self._show_group_results)
        self._month_timer = QTimer(self)
        self._month_timer.setSingleShot(True)
        self._month_timer.setInterval(650)
        self._month_timer.timeout.connect(self._request_month)

        self._osd_timer = QTimer(self)
        self._osd_timer.setInterval(500)
        self._osd_timer.timeout.connect(self._poll_osd_time)
        self._resume_timer = QTimer(self, singleShot=True)
        self._resume_timer.timeout.connect(self._retry_playback)
        self._zoom_aux = None
        self._zoom_release = QTimer(self, singleShot=True, interval=12000)
        self._zoom_release.timeout.connect(self._release_hidden_tiles)
        self._tile_timer = QTimer(self)
        self._tile_timer.setSingleShot(True)
        self._tile_timer.setInterval(15)
        self._tile_timer.timeout.connect(self._start_secondary_tiles)
        self._layout_playback_grid()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        splitter = self.details_splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(6)
        splitter.setChildrenCollapsible(False)

        self.filter_pane = QFrame()
        self.filter_pane.setObjectName("FilterPane")
        filters = QVBoxLayout(self.filter_pane)
        filters.setContentsMargins(0, 0, 0, 0)
        filters.setSpacing(6)

        date_row = QHBoxLayout()
        date_row.addWidget(QLabel("录像日期"))
        date_row.addStretch()
        today_btn = QPushButton(icon("calendar"), "今天")
        today_btn.clicked.connect(lambda: self.calendar.setSelectedDate(QDate.currentDate()))
        date_row.addWidget(today_btn)
        filters.addLayout(date_row)

        self.calendar = RecordingCalendar()
        self.calendar.setFirstDayOfWeek(Qt.DayOfWeek.Sunday)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        self.calendar.setGridVisible(True)
        self.calendar.setMaximumDate(QDate.currentDate())
        self.calendar.selectionChanged.connect(self._schedule_search)
        self.calendar.currentPageChanged.connect(lambda *_: self._month_timer.start())
        filters.addWidget(self.calendar)
        self.calendar_status = QLabel("蓝点表示当天有录像")
        self.calendar_status.setWordWrap(True)
        self.calendar_status.setProperty("muted", True)
        filters.addWidget(self.calendar_status)

        time_row = QHBoxLayout()
        self.query_start_time = QTimeEdit(QTime(0, 0))
        self.query_end_time = QTimeEdit(QTime(23, 59, 59))
        for label, editor in (("从", self.query_start_time), ("至", self.query_end_time)):
            editor.setDisplayFormat("HH:mm:ss")
            editor.setKeyboardTracking(False)
            editor.timeChanged.connect(self._schedule_search)
            time_row.addWidget(QLabel(label))
            time_row.addWidget(editor)
        filters.addLayout(time_row)

        self.search_btn = QPushButton(icon("reload"), "刷新录像")
        self.search_btn.clicked.connect(self._refresh_recordings)
        filters.addWidget(self.search_btn)
        filters.addStretch(1)

        left_pane = QWidget()
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        self.camera_title = QLabel("录像回放")
        self.camera_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.camera_title.setStyleSheet("font-weight: 600; padding: 4px 6px;")
        camera_row = QHBoxLayout()
        self.back_live_btn = QPushButton(icon("video-camera"), "返回实时")
        self.back_live_btn.setToolTip("返回实时监控")
        self.back_live_btn.clicked.connect(self.live_requested)
        camera_row.addWidget(self.back_live_btn)
        camera_row.addWidget(self.camera_title, 1)
        self.choose_channels_btn = QPushButton("选择回放通道…")
        self.choose_channels_btn.clicked.connect(self.choose_channels)
        camera_row.addWidget(self.choose_channels_btn)
        self.connect_device_btn = QPushButton(icon("link"), "连接设备")
        self.connect_device_btn.clicked.connect(self.connect_device)
        self.connect_device_btn.hide()
        self.return_grid_btn = QPushButton("返回分屏")
        self.return_grid_btn.setToolTip("双击画面或按 Esc 返回分屏")
        self.return_grid_btn.clicked.connect(self.exit_zoom)
        camera_row.addWidget(self.connect_device_btn)
        camera_row.addWidget(self.return_grid_btn)
        left_layout.addLayout(camera_row)

        video_area = QWidget()
        video_area.setMinimumHeight(220)
        self.video_grid_layout = QGridLayout(video_area)
        self.video_grid_layout.setContentsMargins(0, 0, 0, 0)
        self.video_grid_layout.setSpacing(4)
        self._primary_tile = PlaybackTile(video_area)
        self.video_stage = self._primary_tile.stage
        self.video_placeholder = self._primary_tile.placeholder
        self.video_surface = self._primary_tile.surface
        self._primary_tile.double_clicked.connect(self._on_primary_double_clicked)
        self._secondary_tiles: list[PlaybackTile] = []
        left_layout.addWidget(video_area, 1)

        timeline_head = QHBoxLayout()
        self.timeline = TimelineWidget()
        timeline_head.addWidget(QLabel("录像时间轴"))
        timeline_head.setSpacing(4)

        def control(text, hint, action):
            button = QPushButton(text)
            button.setFixedWidth(52 if text == "全天" else 30)
            button.setStyleSheet("padding: 3px 2px; font-weight: 600;")
            button.setToolTip(hint)
            button.setAccessibleName(hint)
            button.clicked.connect(action)
            timeline_head.addWidget(button)
            return button

        earlier = control("‹", "向前平移半屏", lambda: self.timeline.pan(-1))
        smaller = control("−", "缩小时间轴", lambda: self.timeline.zoom(-1))
        span = QLabel()
        span.setAlignment(Qt.AlignmentFlag.AlignCenter)
        span.setMinimumWidth(span.fontMetrics().horizontalAdvance("24 小时") + 8)
        timeline_head.addWidget(span)
        larger = control("＋", "放大时间轴", lambda: self.timeline.zoom(1))
        later = control("›", "向后平移半屏", lambda: self.timeline.pan(1))
        reset = control("全天", "恢复 24 小时时间轴", self.timeline.reset_view)

        def show_range():
            seconds = self.timeline.span
            span.setText(f"{seconds//3600} 小时" if seconds >= 3600 else
                         f"{seconds//60} 分钟" if seconds >= 60 else f"{seconds} 秒")
            smaller.setEnabled(seconds < 86400)
            reset.setEnabled(seconds < 86400)
            larger.setEnabled(seconds > self.timeline.SPANS[-1])
            earlier.setEnabled(self.timeline.offset > 0)
            later.setEnabled(self.timeline.offset + seconds < 86400)

        self.timeline.view_changed.connect(show_range)
        show_range()
        timeline_head.addStretch()
        self.seek_time = QTimeEdit(QTime(0, 0))
        self.seek_time.setAccessibleName("回放定位时间")
        self.seek_time.setDisplayFormat("HH:mm:ss")
        self.seek_time.setKeyboardTracking(False)
        self.seek_time.setEnabled(False)
        self.seek_time.timeChanged.connect(lambda t: self._on_timeline_seek(self._combine_selected_date(t)))
        timeline_head.addWidget(self.seek_time)
        left_layout.addLayout(timeline_head)

        self.timeline.seek_requested.connect(self._on_timeline_seek)
        left_layout.addWidget(self.timeline)

        ctrl_card = QFrame()
        ctrl_card.setObjectName("ToolbarCard")
        self.transport_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, ctrl_card)
        self.transport_layout.setContentsMargins(8, 5, 8, 5)
        self.transport_layout.setSpacing(4)
        c_layout = QHBoxLayout()
        self.transport_layout.addLayout(c_layout)
        c_layout.setSpacing(4)

        self.back_btn = QPushButton(icon("backward"), "−30 秒")
        self.back_btn.clicked.connect(lambda: self._skip_seconds(-30))
        self.forward_btn = QPushButton(icon("forward"), "+30 秒")
        self.forward_btn.clicked.connect(lambda: self._skip_seconds(30))
        self.pause_btn = QPushButton(icon("pause"), "暂停")
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        self.stop_btn = QPushButton(icon("stop"), "停止")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        self.cap_btn = QPushButton(icon("camera"), "抓图")
        self.cap_btn.clicked.connect(self._on_capture_playback)
        for btn in (self.back_btn, self.pause_btn, self.stop_btn, self.forward_btn):
            c_layout.addWidget(btn)

        speeds = QHBoxLayout()
        speeds.setSpacing(4)
        self.transport_layout.addLayout(speeds)
        self.speed_buttons = {}
        for speed in (0.5, 1, 2, 4, 8, 16, 32):
            button = QPushButton(f"{speed}×")
            if speed >= 16:
                button.setToolTip("最高可用倍速取决于录像机和 SDK 支持情况")
            button.setStyleSheet("padding-left: 7px; padding-right: 7px;")
            button.clicked.connect(lambda _=False, value=speed: self._set_speed(value))
            self.speed_buttons[speed] = button
            speeds.addWidget(button)

        speeds.addStretch()
        speeds.addWidget(self.cap_btn)
        self.play_fullscreen_btn = QPushButton(icon("fullscreen"), "全屏")
        self.play_fullscreen_btn.setToolTip("F11 全屏，Esc 退出")
        self.play_fullscreen_btn.clicked.connect(self.fullscreen_requested)
        speeds.addWidget(self.play_fullscreen_btn)
        left_layout.addWidget(ctrl_card)

        status_row = QHBoxLayout()
        self.osd_label = QLabel("选择通道与日期后自动播放")
        self.osd_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_row.addWidget(self.osd_label, 1)
        self.sound_btn = QPushButton(icon("audio-muted"), "开启声音")
        self.sound_btn.clicked.connect(self._toggle_sound)
        self.sound_btn.setEnabled(False)
        status_row.addWidget(self.sound_btn)
        self.export_btn = QPushButton(icon("download", accent=True), "导出回放")
        self.export_btn.setProperty("accent", True)
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._on_export_clicked)
        status_row.addWidget(self.export_btn)
        self.details_btn = QPushButton(icon("ordered-list"), "录像片段")
        self.details_btn.setCheckable(True)
        status_row.addWidget(self.details_btn)
        left_layout.addLayout(status_row)
        splitter.addWidget(left_pane)
        self._set_transport_enabled(False)

        self.details_pane = right_pane = QWidget()
        right_pane.setMinimumWidth(300)
        right_pane.setMaximumWidth(400)
        self.details_btn.toggled.connect(self._on_details_toggled)
        r_layout = QVBoxLayout(right_pane)
        r_layout.setContentsMargins(0, 0, 0, 0)
        r_layout.setSpacing(8)

        seg_header = QHBoxLayout()
        self.seg_count_label = QLabel("录像片段列表（双击片段可直接回放）")
        self.seg_count_label.setStyleSheet("font-weight: 600;")
        seg_header.addWidget(self.seg_count_label)
        seg_header.addStretch(1)
        r_layout.addLayout(seg_header)

        self.seg_table = QTableWidget(0, 3)
        self.seg_table.setHorizontalHeaderLabels(["开始时间", "结束时间", "大小"])
        self.seg_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.seg_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.seg_table.setAlternatingRowColors(True)
        self.seg_table.verticalHeader().setVisible(False)
        self.seg_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.seg_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.seg_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.seg_table.itemDoubleClicked.connect(self._on_segment_double_clicked)
        r_layout.addWidget(self.seg_table, 1)

        splitter.addWidget(right_pane)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        right_pane.hide()

        root.addWidget(splitter, 1)

    def set_directories(self, export_dir: Path, capture_dir: Path) -> None:
        self.export_dir = export_dir
        self.capture_dir = capture_dir

    def set_access(self, level):
        self.level = level
        self.cap_btn.setVisible(level >= Level.EXPORT)
        self.export_btn.setVisible(level >= Level.EXPORT)
        self.exports.set_allowed(level >= Level.EXPORT)
        if level < Level.PLAYBACK:
            self.set_active(False)

    def set_active(self, active: bool, *, camera: tuple[str, int | None] | None = None) -> None:
        if active and self.level < Level.PLAYBACK:
            return
        changed = active != self._active
        self._active = active
        if not active:
            if changed:
                self._restore = None
                self._user_stopped = False
                self._day_timer.stop()
                self._month_timer.stop()
                self._cancel_search("day")
                self._cancel_search("month")
                self._desired_query = None
                self._desired_month = None
                self._pending_day_cache = None
                self.stop_playback()
            return
        if camera:
            self.select_camera(*camera)
        if changed:
            self._schedule_search()

    def shutdown(self) -> None:
        if not self._closing:
            self.begin_shutdown()
            self.finish_shutdown()

    def begin_shutdown(self):
        self._zoom_release.stop()
        if self._closing:
            return
        self._closing = True
        self._cancel_audio_check()
        self._active = False
        self._day_timer.stop()
        self._month_timer.stop()
        self.stop_playback()
        self._cancel_search("day")
        self._cancel_search("month")
        self.exports.begin_shutdown()

    def finish_shutdown(self):
        self.exports.finish_shutdown()
        self._status_devices.shutdown(wait=True, cancel_futures=True)
        self._executor.shutdown(wait=True)
        self._open_pool.shutdown(wait=True)
        self._retire_pool.shutdown(wait=True)
        self._tile_pool.shutdown(wait=True)
        self._search_pool.shutdown(wait=True, cancel_futures=True)

    @property
    def _play_handle(self) -> int:
        return self._primary_tile.handle

    def _audio_channels(self):
        tiles = [self._zoom_aux or self._primary_tile] if self._single_view else [self._primary_tile, *self._secondary_tiles]
        return {tile.handle: self._streams[tile].camera[0] for tile in tiles
                if tile.handle >= 0 and tile.channel and tile in self._streams}

    def _toggle_sound(self):
        device = next(iter(self._audio_channels().values()), None)
        if device is not None:
            self._sound_devices.symmetric_difference_update({device})
            self._sync_audio()

    def _sound_hint(self, message):
        button = self.sound_btn
        button.setToolTip(message)
        QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), message, button, button.rect(), 5000)
        self.log_emitted.emit("WARN", message)

    def _start_audio_check(self, handle):
        if self._audio_check or not callable(getattr(self.sdk, "begin_audio_probe", None)):
            return
        check = self._audio_check = (handle, AudioPresence())

        def attached(_, error):
            if self._audio_check is not check:
                return
            if error:
                self._audio_check = None
                self.log_emitted.emit("INFO", f"回放声音检测不可用，保留监听：{error}")
            else:
                self._audio_timer.start()

        self._submit_playback(lambda: self.sdk.begin_audio_probe(*check), attached)

    def _cancel_audio_check(self):
        self._audio_timer.stop()
        check, self._audio_check = self._audio_check, None
        if check:
            self._submit_playback(lambda: self.sdk.end_audio_probe(*check),
                                  lambda _, err: self.log_emitted.emit("WARN", f"结束回放声音检测失败：{err}") if err else None)

    def _finish_audio_check(self):
        if not self._audio_check:
            return
        handle, probe = self._audio_check
        self._cancel_audio_check()
        if (not probe.received and handle == self._wanted_audio == self._listening
                and handle in self._audio_channels() and self._active and not self._closing):
            self.sound_btn.setToolTip("当前录像暂未检测到音频，切换到有声通道后自动监听。")

    def _sync_audio(self):
        channels = self._audio_channels()
        handle, device = next(iter(channels.items()), (None, None))
        self._wanted_audio = handle if device in self._sound_devices else None
        active = self._wanted_audio is not None
        self.sound_btn.setEnabled(bool(channels))
        self.sound_btn.setText("关闭声音" if active else "开启声音")
        self.sound_btn.setIcon(icon("sound" if active else "audio-muted", accent=active))
        self.sound_btn.setToolTip("本次登录按设备记住回放声音，监听首个播放画面或当前放大画面。")
        blocked = (self._closing or self._is_paused or self._speed != 1 or self._seek_pending is not None
                   or self._control_pending is not None)
        target = None if blocked else self._wanted_audio
        if self._audio_check and self._audio_check[0] != target:
            self._cancel_audio_check()
        if blocked and active:
            self.sound_btn.setText("取消监听")
            self.sound_btn.setToolTip("正常速度播放后恢复监听")
        self._audio_revision += 1
        revision = self._audio_revision
        if target is None and self._listening is None and not self._audio_pending:
            return
        self._audio_pending = True

        def apply():
            if self._listening is not None and self._listening != target:
                old = self._listening
                try:
                    self.sdk.set_playback_sound(old, False)
                except Exception:
                    # Retiring handles are about to be stopped by the same coordinator.
                    if old not in channels:
                        self._listening = None
                    raise
                else:
                    self._listening = None
            if target is not None and revision == self._audio_revision and self._listening != target:
                self.sdk.set_playback_sound(target, True)
                self._listening = target

        def finished(_, error):
            if revision != self._audio_revision:
                return
            self._audio_pending = False
            if error:
                self._wanted_audio = self._listening
                self.sound_btn.setText("关闭声音" if self._listening is not None else "开启声音")
                self.sound_btn.setIcon(icon("sound" if self._listening is not None else "audio-muted"))
                self.osd_label.setText(f"回放声音切换失败：{error}")
                self._sound_hint(self.osd_label.text())
            elif target is not None and self._listening == target:
                self._start_audio_check(target)
        self._submit_playback(apply, finished)

    def _submit_playback(self, action, completed=None, *, opening=None, surface=None) -> None:
        def run() -> None:
            try:
                result = action()
            except Exception as exc:
                self._playback_finished.emit(completed, None, exc)
            else:
                if completed is not None:
                    self._playback_finished.emit(completed, result, None)

        def coordinate() -> None:
            if opening is not None:
                opening.starting = self._open_pool.submit(run)
                return
            fence = self._retiring.get(surface)
            if fence is not None and not fence.done():
                fence.add_done_callback(lambda _: run())
                return
            run()

        self._executor.submit(coordinate)

    def _on_playback_finished(self, completed, result, error) -> None:
        if not self._closing:
            if completed is not None:
                completed(result, error)
            elif error is not None:
                self.log_emitted.emit("WARN", f"停止录像回放失败：{error}")

    def exit_zoom(self) -> bool:
        if not self._single_view:
            return False
        self._set_single_view(False)
        if self._primary_tile not in self._streams:
            self._normalize_selection()
            self._schedule_search(force=True)
        return True

    def _release_hidden_tiles(self):
        if not self._single_view:
            return
        # Keep the master clock and the visible surface. Never rebind a live HWND.
        hidden = [tile for tile in self._secondary_tiles if tile is not self._zoom_aux]
        for tile in hidden:
            tile.retry_due = None
        self._stop_tiles(hidden)

    def _set_single_view(self, single: bool) -> None:
        if self._single_view != single:
            self._single_view = single
            if single:
                self._zoom_release.start()
            else:
                self._zoom_release.stop()
                self._zoom_aux = None
            self._layout_playback_grid()
            self._sync_audio()

    def _on_primary_double_clicked(self) -> None:
        if len(self._camera_entries()) > 1:
            if not self.exit_zoom():
                self._set_single_view(True)

    def _focus_tile(self, tile: PlaybackTile) -> None:
        if self.exit_zoom():
            return
        if tile.handle >= 0 and self._play_handle >= 0:
            self._zoom_aux = tile
            self._set_single_view(True)
            return
        if self._key_for(tile.channel) and self._selected_device is not None:
            snapshot = self._snapshot()
            self._selected_device, self._selected_channel = tile.channel
            self._single_view = True
            self._schedule_search(force=True)
            if snapshot and (camera := self._camera_key()):
                snapshot.camera = camera
                self._restore = snapshot

    def _available_cameras(self) -> tuple[tuple[int, str, str, bool], ...]:
        model = self._camera_models.get(self._selected_device) if self._selected_device else None
        return model[1] if model else ()

    @property
    def _mixed(self):
        return len({dev for dev, _ in self._playback_channels}) > 1

    @property
    def _group_playing(self):
        return not self._single_view and len(self._playback_channels) > 1

    def _camera_entries(self):
        visible = []
        for dev, number in self._playback_channels:
            model = self._camera_models.get(dev)
            entry = next((entry for entry in model[1] if entry[0] == number), None) if model else None
            if not entry and not self._mixed:
                continue
            _, label, detail, online = entry or (number, f"通道 {number}", "未连接", False)
            if self._mixed:
                label = f"{self._devices[dev].name} · {label}"
            visible.append(((dev, number), label, detail, online))
        return tuple(visible)

    def _key_for(self, ref):
        if not self._active or ref is None:
            return None
        dev, channel = ref
        model = self._camera_models.get(dev)
        if model and any(c[0] == channel for c in model[1]):
            return dev, model[0], channel
        return None

    def choose_channels(self, *, candidates=None) -> None:
        dialog = ChannelPicker(self._devices.values(), self.device_manager, self, limit=self.MAX_CHANNELS,
                               selected=self._playback_channels if candidates is None else candidates[:self.MAX_CHANNELS],
                               delegate=PlaybackChannelDelegate, candidates=candidates)
        if dialog.exec():
            self.select_cameras(tuple((c.device_id, c.channel_no) for c in dialog.selected()))
        dialog.deleteLater()

    def edit_group(self, ref, target=None, *, remove=False):
        """Keep the master running whenever only a secondary slot changes."""
        refs = list(self._playback_channels)
        if remove:
            if ref not in refs:
                return
            refs.remove(ref)
        elif ref in refs or not self._key_for(ref):
            return
        elif target is not None:
            if target not in refs:
                return
            refs[refs.index(target)] = ref
        elif len(refs) < self.MAX_CHANNELS:
            refs.append(ref)
        else:
            return
        primary = (self._selected_device, self._selected_channel)
        if primary in refs and self._camera_key():
            self._playback_channels = tuple(refs)
            self._single_view = False
            self._schedule_search(refresh=True)
            if self._desired_query and self._result_query == self._desired_query:
                self._cancel_search("day")
                for mapping in (self._day_by_channel, self._day_errors, self._channel_ranges,
                                self._unavailable_day_channels):
                    for removed in set(mapping) - set(refs):
                        mapping.pop(removed)
                self._gap_tiles = {tile for tile in self._gap_tiles if tile.channel in refs}
                self._group_query = len(refs) > 1
                self._pending_day_cache = self._cached_range(self._desired_query)
                if self._group_query:
                    self._start_day_query()
                else:
                    rows = self._day_by_channel.get(primary, self._pending_day_cache)
                    self._channel_ranges.clear()
                    if rows is not None:
                        self._populate_segments([s for s in rows if s.stop_time > self._desired_query[-2]
                                                 and s.start_time < self._desired_query[-1]])
            self._check_clocks()
            return
        snapshot = self._snapshot()
        if snapshot is None and self._current_time and self._active_play_end and refs:
            camera = next((self._key_for(r) for r in refs if self._key_for(r)), None)
            if camera:
                snapshot = _PlaybackResume(camera, self._current_time, self._active_play_end, self._speed, self._is_paused)
        self.select_cameras(refs, fallback=ref[0])
        if snapshot and (camera := self._camera_key()):
            snapshot.camera = camera
            self._restore = snapshot

    def select_channels(self, device_id: str, channels: tuple[int, ...]) -> None:
        self.select_cameras(tuple((device_id, ch) for ch in channels), fallback=device_id)

    def select_cameras(self, refs, *, fallback=None):
        refs = tuple(dict.fromkeys(refs))
        if len(refs) > self.MAX_CHANNELS or any(key not in self._devices for key, _ in refs):
            return
        reselected = refs == self._playback_channels
        self._playback_channels = refs
        self._selected_device, self._selected_channel = refs[0] if refs else (fallback, None)
        self._single_view = False
        self._clock_retry.stop()
        self._clock_attempts.clear()
        self._checked_clocks.clear()
        self._clock_alerts.clear()
        self.camera_title.setToolTip("")
        self._normalize_selection()
        self._schedule_search(force=True, bypass_cache=reselected)
        self._check_clocks()

    def _check_clocks(self):
        if not self._mixed or not self._active or not hasattr(self.sdk, "get_device_time"):
            return
        current = {(dev, model[0]) for dev, model in self._camera_models.items()}
        self._checked_clocks.intersection_update(current)
        for key in self._clock_attempts.keys() - current:
            del self._clock_attempts[key]
        for dev in dict.fromkeys(d for d, _ in self._playback_channels):
            if dev in self._camera_models:
                key = (dev, self._camera_models[dev][0])
                if key not in self._checked_clocks:
                    try:
                        self.device_manager.request_device_clock(dev)
                    except RuntimeError:
                        self._clock_attempts[key] = self._clock_attempts.get(key, 0) + 1
                        if self._clock_attempts[key] <= 3:
                            self._clock_retry.start()
                        continue
                    self._checked_clocks.add(key)

    def _clock_result(self, device, sync, reading, error):
        if not self._active or not self._mixed or not reading or device not in self._devices:
            return
        if not any(d == device for d, _ in self._playback_channels):
            return
        if not reading.in_sync:
            message = f"{self._devices[device].name} 时差 {reading.offset_seconds:+d} 秒，请核对录像机时间"
            self._clock_alerts[device] = message
            self.log_emitted.emit("WARN", message)
        else:
            self._clock_alerts.pop(device, None)
        self.camera_title.setToolTip("\n".join(self._clock_alerts.values()))

    def fit_surfaces(self):
        for tile in (self._primary_tile, *self._secondary_tiles):
            self._fit_tile(tile)

    def _fit_tile(self, tile):
        aspect = None
        if tile.channel:
            dev, number = tile.channel
            user = self._camera_models.get(dev, (None,))[0]
            aspect = self.device_manager.video_aspect(dev, user, number, 0, playback=True)
        tile.surface.fit_video(self.aspect_mode, aspect=aspect)

    def _layout_playback_grid(self) -> None:
        visible = self._camera_entries()
        selected = (self._selected_device, self._selected_channel)
        self._primary_tile.channel = selected if self._selected_channel is not None else None
        key = (
            self._single_view, self._selected_device,
            tuple(item[0] for item in visible), self._selected_channel,
        )
        if key == self._grid_key:
            names = {item[0]: item[1] for item in visible}
            self._primary_tile.caption.setText(names.get(selected, ""))
            for tile in self._secondary_tiles:
                if tile.channel is not None:
                    tile.caption.setText(names.get(tile.channel, ""))
            return
        self._grid_key = key
        self._tile_timer.stop()
        if not self._single_view:
            self._zoom_aux = None
            self._zoom_release.stop()
        wanted = {ref for ref, *_ in visible if ref != selected}
        unused = [t for t in self._secondary_tiles if t.channel not in wanted]
        self._stop_tiles(unused)
        for tile in unused:
            tile.channel = None
            tile.retry_due = None
            tile.retry_attempts = 0
            tile.corrected_at = float("-inf")
            tile.hide()
        if self._zoom_aux in unused:
            self._zoom_aux = None
        layout = self.video_grid_layout
        while layout.count():
            layout.takeAt(0)

        self.return_grid_btn.setVisible(self._single_view and len(visible) > 1)

        primary = self._primary_tile
        current = next(
            (item for item in visible if item[0] == selected),
            visible[0] if visible else None,
        )
        primary.caption.setVisible(not self._single_view and current is not None)
        primary.caption.setText(current[1] if current else "")
        count = 1 if self._single_view else max(1, len(visible))
        columns = 3 if count > 4 else min(count, 2)
        rows = (count + columns - 1) // columns
        for index in range(3):
            layout.setRowStretch(index, int(index < rows))
            layout.setColumnStretch(index, int(index < columns))
        if count == 1:
            focus = self._zoom_aux or primary
            for tile in (primary, *self._secondary_tiles):
                tile.setVisible(tile is focus)
            focus.caption.hide()
            layout.addWidget(focus, 0, 0)
            return

        while len(self._secondary_tiles) < count - 1:
            tile = PlaybackTile(layout.parentWidget())
            tile.double_clicked.connect(lambda slot=tile: self._focus_tile(slot))
            self._secondary_tiles.append(tile)
        retained = {t.channel: t for t in self._secondary_tiles if t.channel}
        free = iter(t for t in self._secondary_tiles if t.channel is None)
        ordered = []
        for index, item in enumerate(visible):
            tile = primary if item is current else retained.get(item[0]) or next(free)
            if tile is not primary:
                ordered.append(tile)
                if tile.channel != item[0]:
                    tile.channel = item[0]
                    tile.placeholder.setText("双击查看")
                tile.caption.setText(item[1])
                tile.caption.show()
            row, column = divmod(index, columns)
            layout.addWidget(tile, row, column)
            tile.show()
        self._secondary_tiles = ordered + list(free)
        self._queue_secondary_playback()

    def _queue_secondary_playback(self, *, start: datetime | None = None) -> None:
        if self._active and any(t.handle >= 0 for t in self._streams) and any(
            tile.channel is not None for tile in self._secondary_tiles
        ):
            self._tile_start_time = start or self._current_time or self._active_play_start
            self._tile_timer.start()

    def _start_secondary_tiles(self) -> None:
        if self._active_play_start is None or not self._active:
            return
        if self._control_pending is not None or self._seek_pending is not None:
            self._tile_timer.start()
            return
        for tile in self._secondary_tiles:
            if self._single_view and tile is not self._zoom_aux:
                continue
            if tile.channel is not None and tile not in self._streams and tile.retry_due is None:
                self._start_tile(tile, start=self._tile_start_time)

    def _start_tile(self, tile: PlaybackTile, *, start: datetime | None = None) -> bool:
        camera = self._key_for(tile.channel)
        if not camera:
            tile.placeholder.setText("录像机未连接或通道不可用")
            return False
        start = start or self._current_time or self._active_play_start
        end = (self._desired_query[-1] if self._desired_query and tile is not self._primary_tile
               else self._active_play_end)
        if not camera or tile.channel not in self._playback_channels or not start or not end or start >= end:
            return False
        if tile.channel in self._unavailable_day_channels:
            tile.placeholder.setText(self._unavailable_day_channels[tile.channel])
            return False
        self._start_stream(tile, camera, start, end)
        return True

    def _start_stream(
        self, tile: PlaybackTile, camera: tuple[str, int, int], start: datetime, end: datetime,
    ) -> None:
        if self.level < Level.PLAYBACK:
            return
        hold = self._export_holds.get(tile)
        if hold and hold.camera == camera:
            return
        self._export_holds.pop(tile, None)
        if self._group_playing and not self._covered(tile.channel, start):
            self._gap_tiles.add(tile)
            tile.placeholder.setText("所选时段没有录像" if not self._day_by_channel.get(tile.channel) else "该时段无录像")
            return
        self._gap_tiles.discard(tile)
        tile.stage.setCurrentWidget(tile.placeholder)
        tile.placeholder.setText("正在定位回放…")
        self._fit_tile(tile)
        request = _PlaybackStream(camera, start, end)
        self._streams[tile] = request
        submitted = time.monotonic()

        def start_stream(hwnd: int, speed: float, paused: bool) -> None:
            if request.cancelled.is_set():
                return
            _, user_id, channel = request.camera
            if self.level < Level.PLAYBACK or (self.channel_guard and not self.channel_guard(*camera)):
                raise PermissionError("没有回放权限")
            try:
                request.handle = self.sdk.start_playback_by_time(user_id, channel, start, end, hwnd)
            except PlaybackStopError as exc:
                request.handle = exc.stream
                raise
            if request.cancelled.is_set():
                return
            for command in self._speed_commands(speed):
                self.sdk.playback_control(request.handle, command)
            if paused:
                self.sdk.playback_control(request.handle, NET_DVR_PLAYPAUSE)

        def started(_result, error) -> None:
            nonlocal initial
            if self._streams.get(tile) is not request:
                return
            camera_now = self._key_for(tile.channel)
            if camera_now != request.camera:
                self._stop_tile(tile)
                return
            if error is not None:
                if self._group_playing and tile is self._primary_tile:
                    self._retry_tile(tile, str(error))
                    self._osd_timer.start()
                    self._start_secondary_tiles()
                    return
                if tile is self._primary_tile:
                    resume = self._resume
                    self.stop_playback()
                    if resume:
                        self._schedule_resume(resume, str(error))
                    else:
                        self.video_placeholder.setText("回放启动失败")
                        self.osd_label.setText(f"回放失败 · {error}")
                        self.log_emitted.emit("ERROR", f"回放启动失败：{error}")
                elif tile.retry_attempts:
                    self._retry_tile(tile, str(error))
                else:
                    self._stop_tile(tile, "当前时段无法回放")
                return
            if self._control_pending is not None:
                QTimer.singleShot(20, self, lambda: started(None, None))
                return
            # A late opener missed controls sent to already visible streams.
            if initial != (self._speed, self._is_paused):
                old_speed, old_paused = initial
                initial = new_speed, new_paused = self._speed, self._is_paused
                commands = []
                if old_speed != new_speed:
                    commands.extend((NET_DVR_PLAYNORMAL, *self._speed_commands(new_speed)))
                if old_paused != new_paused:
                    commands.append(NET_DVR_PLAYPAUSE if new_paused else NET_DVR_PLAYRESTART)

                def catch_up():
                    for cmd in commands:
                        if request.cancelled.is_set():
                            return
                        self.sdk.playback_control(request.handle, cmd)

                self._submit_playback(catch_up, started)
                return
            tile.handle = request.handle
            self._sync_audio()
            tile.healthy_since = time.monotonic()
            if self._group_playing and tile is not self._primary_tile and self._play_handle < 0:
                self._set_transport_enabled(True)
                self._update_pause_button()
                self.cap_btn.setEnabled(False)
                self._osd_timer.start()
            if tile is self._primary_tile:
                self.log_emitted.emit("INFO", f"通道 {camera[2]} 回放句柄就绪 {(time.monotonic() - submitted)*1000:.0f} ms")
                if self._seek_pending is None and not any(t is not tile and t.handle >= 0 for t in self._streams):
                    self._set_play_time(start)
                self._set_transport_enabled(True)
                self._update_pause_button()
                self._osd_timer.start()
                if self._zoom_aux and self._zoom_aux not in self._streams:
                    self._queue_secondary_playback(start=start)
                if self._resume:
                    self.log_emitted.emit("INFO", f"已重新启动回放 · 录像时间 {start:%Y-%m-%d %H:%M:%S}")

        initial = None

        def prepare(_result=None, _error=None) -> None:
            nonlocal initial
            if self._closing or self._streams.get(tile) is not request:
                return
            if _error is not None:
                started(None, _error)
                return
            if self._control_pending is not None:
                QTimer.singleShot(25, self, prepare)
                return
            tile.stage.setCurrentWidget(tile.surface)
            try:
                hwnd = tile.surface.decoder_hwnd()
            except Exception as exc:
                started(None, exc)
                return
            initial = speed, paused = self._speed, self._is_paused
            self._submit_playback(
                lambda: start_stream(hwnd, speed, paused), started, opening=request,
            )

        def ensure_released():
            old = self._failed_stops.get(tile)
            if old is not None:
                self.sdk.stop_playback(old)
                del self._failed_stops[tile]

        # Retry only on the open pool. The coordinator never blocks on a DLL.
        def after_close(_result=None, _error=None):
            if self._closing or self._streams.get(tile) is not request:
                return
            if tile in self._failed_stops:
                self._submit_playback(ensure_released, prepare, opening=request)
            else:
                prepare()

        self._submit_playback(lambda: None, after_close, surface=tile)

    def _stop_tile(self, tile: PlaybackTile, text: str = "双击查看") -> None:
        self._stop_tiles((tile,), text)

    def _stop_tiles(self, tiles, text: str = "双击查看") -> None:
        requests = []
        for tile in tiles:
            self._export_holds.pop(tile, None)
            request = self._streams.pop(tile, None)
            tile.handle = -1
            if request is not None:
                request.cancelled.set()
                requests.append((tile, request))
            tile.stage.setCurrentWidget(tile.placeholder)
            tile.placeholder.setText(text)

        def stop_stream(tile, request, prior):
            try:
                if prior is not None:
                    prior.result()
                if request.starting is not None:
                    request.starting.result()
                if request.handle >= 0:
                    self.sdk.stop_playback(request.handle)
            except Exception as exc:
                if request.handle >= 0:
                    self._failed_stops[tile] = request.handle
                self.log_emitted.emit("WARN", f"停止回放失败：{exc}")

        def retire():
            for tile, request in requests:
                self._retiring[tile] = self._retire_pool.submit(stop_stream, tile, request, self._retiring.get(tile))

        if requests:
            self._sync_audio()
            self._submit_playback(retire)

    def _poll_devices(self, streams, action, finished, *, primary=None):
        # Only the Qt thread owns the admission set. Keep a lane occupied
        # across seeks until the old native call actually returns.
        groups = {}
        for item in streams:
            groups.setdefault(item[1].camera[0], []).append(item)
        if primary is not None:
            for group in groups.values():
                group.sort(key=lambda item: item[0] is not primary)

        def read(device, items):
            def deliver(statuses, error):
                self._poll_pending.discard(device)
                finished(statuses, error)

            try:
                statuses = []
                for item in items:
                    began = time.monotonic()
                    status = action(item)
                    if status is not None:
                        if item[0] is primary and len(items) > 1:
                            # Show the master clock before slower siblings finish.
                            # Only the final delivery frees this device for polling.
                            self._playback_finished.emit(finished, [(*status, began)], None)
                            continue
                        statuses.append((*status, began))
            except Exception as exc:
                self._playback_finished.emit(deliver, None, exc)
            else:
                self._playback_finished.emit(deliver, statuses, None)

        for device, items in groups.items():
            if device not in self._poll_pending and len(self._poll_pending) < self.MAX_CHANNELS:
                self._poll_pending.add(device)
                self._status_devices.submit(read, device, items)

    def _run_tiles(self, action, items):
        if len(items) < 2:
            return [action(item) for item in items]
        return list(self._tile_pool.map(action, items))

    def _stop_secondary_playback(self, *, include_primary: bool = False) -> None:
        self._tile_timer.stop()
        self._tile_start_time = None
        for tile in ([self._primary_tile] if include_primary else []) + self._secondary_tiles:
            tile.retry_due = None
            tile.retry_attempts = 0
            tile.corrected_at = float("-inf")
        tiles = [*self._secondary_tiles]
        if include_primary:
            tiles.insert(0, self._primary_tile)
        self._stop_tiles(tiles)

    def set_fullscreen(self, fullscreen: bool) -> None:
        self.details_pane.setVisible(not fullscreen and self.details_btn.isChecked())
        self.details_btn.setVisible(not fullscreen)
        self.play_fullscreen_btn.setText("退出全屏" if fullscreen else "全屏")
        self.play_fullscreen_btn.setIcon(icon("fullscreen-exit" if fullscreen else "fullscreen"))

    def _snapshot(self) -> _PlaybackResume | None:
        if self._resume and self._resume_timer.isActive():
            return self._resume
        camera = self._camera_key()
        if camera and self._current_time and self._active_play_end and self._primary_tile in self._streams:
            return _PlaybackResume(camera, self._current_time, self._active_play_end,
                                   self._speed, self._is_paused)
        return None

    def refresh_devices(self, devices: list[DeviceConfig]) -> None:
        previous = self._devices.get(self._selected_device)
        self._devices = {dev.id: dev for dev in devices if dev.enabled}
        device_ids = tuple(self._devices)
        models = {}
        for dev in self._devices.values():
            session = self.device_manager.get_session(dev.id)
            if session.status == "online" and session.user_id >= 0:
                cameras = tuple(
                    (ch.channel_no, ch.name,
                     f"通道 {ch.display_index}" + ("" if ch.online else " · 离线"), ch.online)
                    for ch in session.channels
                )
                models[dev.id] = (session.user_id, cameras)
        if (models == self._camera_models and device_ids == self._device_ids
                and previous == self._devices.get(self._selected_device)):
            return
        old = self._camera_key()
        if (self._mixed and not self._single_view and self._active_play_start and self._active
                and all(dev in self._devices for dev, _ in self._playback_channels)):
            previous_models = self._camera_models
            self._camera_models, self._device_ids = models, device_ids
            self._refresh_camera_title()
            self._layout_playback_grid()
            self._check_clocks()
            refresh_index = False
            for tile in (self._primary_tile, *self._secondary_tiles):
                if tile.channel is None:
                    continue
                dev, number = tile.channel
                before = previous_models.get(dev)
                key = self._key_for(tile.channel)
                if key and before and before[0] == key[1] and any(c[0] == number for c in before[1]):
                    continue
                tile.retry_due = None
                tile.retry_attempts = 0
                self._stop_tile(tile, "等待录像机重新连接")
                # A new login may expose different footage on the same channel.
                # Unknown coverage permits immediate playback during the query.
                self._gap_tiles.discard(tile)
                self._day_by_channel.pop(tile.channel, None)
                self._channel_ranges.pop(tile.channel, None)
                self._day_errors.pop(tile.channel, None)
                self._unavailable_day_channels.pop(tile.channel, None)
                refresh_index = True
                if key:
                    if tile is self._primary_tile:
                        for attr in ("_desired_query", "_result_query"):
                            query = getattr(self, attr)
                            if query:
                                setattr(self, attr, (*key, *query[3:]))
                        self._cancel_search("month")
                        self._desired_month = None
                        self.calendar.set_recorded_dates(set())
                        self._month_timer.start(650)
                    if self._group_query and self._desired_query:
                        kind = f"aux:refresh:{dev}:{number}"
                        self._cancel_search(kind)
                        self._submit_search(kind, (*key, *self._desired_query[-2:]))
                    self._start_tile(tile)
            if refresh_index and self._group_query:
                self._dispatch_days()
                self._populate_segments(sorted(
                    (s for rows in self._day_by_channel.values() for s in rows), key=lambda s: s.start_time))
            self.export_btn.setEnabled(any(self._key_for(ref) for ref in self._playback_channels))
            return
        if old and models.get(old[0], (None,))[0] != old[1]:
            self._restore = self._snapshot() or self._restore
        self._camera_models = models
        self._device_ids = device_ids
        self._normalize_selection()
        self._check_clocks()
        if self._restore and (self._selected_device, self._selected_channel) != self._restore.camera[::2]:
            self._restore = None
        self._layout_playback_grid()
        if self._active:
            self._schedule_search(refresh=True)

    def _normalize_selection(self) -> None:
        self._playback_channels = tuple(ref for ref in self._playback_channels if ref[0] in self._devices)
        if self._selected_device not in self._devices:
            self._selected_device = None
        if self._selected_device in self._camera_models and not self._mixed:
            available = {channel for channel, *_ in self._available_cameras()}
            self._playback_channels = tuple(ref for ref in self._playback_channels if ref[1] in available)
        if (self._selected_device, self._selected_channel) not in self._playback_channels:
            self._selected_device, self._selected_channel = next(iter(self._playback_channels), (self._selected_device, None))
        if self._mixed and not self._camera_key() and not self._single_view:
            active = next((ref for ref in self._playback_channels if self._key_for(ref)), None)
            if active:
                self._selected_device, self._selected_channel = active

    def select_camera(self, device_id: str, channel_no: int | None = None) -> None:
        channels = () if channel_no is None else (channel_no,)
        if self._selected_device != device_id or tuple((device_id, n) for n in channels) != self._playback_channels:
            self.select_channels(device_id, channels)

    def select_device_channel(self, device_id: str, channel_no: int) -> None:
        self.select_camera(device_id, channel_no)

    def connect_device(self) -> None:
        device = self._devices.get(self._selected_device) if self._selected_device else None
        if device is not None:
            self.device_manager.connect_device(device)

    def _selected_device_channel(self) -> tuple[str, int, str, str] | None:
        dev_id = self._selected_device
        model = self._camera_models.get(dev_id) if dev_id else None
        if model is None or self._selected_channel is None:
            return None
        label = next((label for channel, label, *_ in model[1] if channel == self._selected_channel), None)
        if label is None:
            return None
        return dev_id, self._selected_channel, self._devices[dev_id].name, label

    def _combine_selected_date(self, t: QTime) -> datetime:
        return datetime.combine(self.calendar.selectedDate().toPython(), t.toPython())

    def _camera_key(self) -> tuple[str, int, int] | None:
        selection = self._selected_device_channel()
        if self._active and selection:
            dev_id, number, *_ = selection
            return dev_id, self._camera_models[dev_id][0], number
        return None

    def _refresh_recordings(self):
        self._cancel_search("month")
        self._month_cache.pop(self._desired_month, None)
        self._schedule_search(force=True, bypass_cache=True)

    def _cached_range(self, desired):
        now = time.monotonic()
        start, end = desired[-2:]
        ttl = self.DAY_CACHE_TTL if start.date() >= date.today() else self.HISTORY_CACHE_TTL
        matches = [(stamp, key) for key, (stamp, segments) in self._day_cache.items()
                   if key[:3] == desired[:3] and key[3] <= start and end <= key[4] and now - stamp < ttl]
        if matches:
            # _apply_day_result filters overlaps and clips the actual playback interval.
            _, key = max(matches, key=lambda entry: entry[0])
            self._day_cache.move_to_end(key)
            return self._day_cache[key][1]
        return None

    def _refresh_camera_title(self):
        selection = self._selected_device_channel()
        if selection:
            _, _, device_name, channel_name = selection
            count = len(self._playback_channels)
            suffix = f"（{count} 路）" if count > 1 else ""
            self.camera_title.setText(f"{device_name}  ·  {channel_name}{suffix}")
        else:
            self.camera_title.setText("录像回放")

    def _schedule_search(self, *_args, force: bool = False, bypass_cache: bool = False, try_next_channel: bool = False, refresh: bool = False) -> None:
        if not refresh and not try_next_channel:
            self._restore = None
            self._user_stopped = False
        camera = self._camera_key()
        start = self._combine_selected_date(self.query_start_time.time())
        end = self._combine_selected_date(self.query_end_time.time())
        desired = (*camera, start, end) if camera and start < end else None
        self.search_btn.setEnabled(camera is not None)
        self.export_btn.setEnabled(camera is not None)
        self.choose_channels_btn.setEnabled(bool(self._devices))
        self._refresh_camera_title()
        if self._desired_month and self._desired_month[:3] != camera:
            self._cancel_search("month")
            self._desired_month = None
            self.calendar.set_recorded_dates(set())
        if desired != self._desired_query or force:
            self._cancel_search("day")
            self._day_by_channel.clear()
            self._day_errors.clear()
            self._channel_ranges.clear()
            self._group_query = False
            if not try_next_channel:
                self._unavailable_day_channels.clear()
            self._desired_query = desired
            self._result_query = None
            self.stop_playback()
            self._populate_segments([])
            self._pending_day_cache = None
            if desired:
                if bypass_cache:
                    for key in tuple(self._day_cache):
                        if (key[0], key[2]) in self._playback_channels and key[3] < end and start < key[4]:
                            self._day_cache.pop(key)
                else:
                    self._pending_day_cache = self._cached_range(desired)
                immediate = force or try_next_channel or self._pending_day_cache is not None
                if self._pending_day_cache is None:
                    self.osd_label.setText("正在查询录像…")
                self._day_timer.start(0 if immediate else 150)
        if desired is None:
            self._pending_day_cache = None
            self._day_timer.stop()
            self.timeline.set_data(start.date(), [])
            self._show_idle_state(camera is not None)
        else:
            self.connect_device_btn.hide()
            if self._play_handle < 0 and not self._resume_timer.isActive():
                self.video_placeholder.setText("正在查询录像…")
        self._layout_playback_grid()
        self._month_timer.start(650)

    def _show_idle_state(self, camera_selected: bool) -> None:
        dev = self._devices.get(self._selected_device) if self._selected_device else None
        session = self.device_manager.get_session(dev.id) if dev else None
        can_connect = session is not None and session.status in ("offline", "error")
        self.connect_device_btn.setVisible(can_connect)
        if camera_selected:
            message = "结束时间须晚于开始时间"
        elif not self._devices:
            message = "请先在左侧添加或启用设备"
        elif self._selected_device is None:
            message = "请选择已启用的设备与通道"
        elif session.status == "connecting":
            message = f"正在连接 {dev.name}…"
        elif session.status == "error":
            message = f"{dev.name} 连接失败 · {session.error_message}"
        elif session.status == "offline":
            message = f"{dev.name} 未连接"
        else:
            message = "请点击「选择回放通道」或双击左侧通道"
        self.osd_label.setText(message)
        self.video_placeholder.setText(message)

    def _cancel_search(self, kind: str) -> None:
        if kind == "day":
            self._group_timer.stop()
            for other in tuple(self._inflight):
                if other.startswith("aux:"):
                    self._cancel_search(other)
        self._queued_searches.pop(kind, None)
        self._running_days.pop(kind, None)
        future = self._search_jobs.pop(kind, None)
        if future:
            future.cancel()
        token = self._inflight.pop(kind, None)
        if token is not None:
            token.set()

    def _submit_search(self, kind: str, key: tuple, *, previous: _MonthEntry | None = None) -> None:
        if self.level < Level.PLAYBACK:
            return
        if self._closing or kind in self._inflight:
            return
        token = self._inflight[kind] = threading.Event()
        _, user_id, channel, start, end = key
        submitted = time.monotonic()
        if kind == "month":
            today = date.today()
            end = min(end, datetime.combine(today, dt_time(23, 59, 59)))
            if previous:
                # Recheck the preceding day for recordings completed after midnight.
                start = max(start, datetime.combine(previous.through - timedelta(days=1), dt_time()))

        def run() -> None:
            try:
                if token.is_set():
                    return
                options = {"cancelled": token.is_set} if getattr(self.sdk, "supports_search_cancel", False) else {}
                entered = time.monotonic()
                if self.level < Level.PLAYBACK or (self.channel_guard and not self.channel_guard(*key[:3])):
                    raise PermissionError("没有录像检索权限")
                found = self.sdk.find_recordings(user_id, channel, start, end, **options)
                if token.is_set():
                    return
                elapsed = (time.monotonic() - submitted) * 1000
                query = "日" if kind != "month" else ("月增量" if previous else "月")
                self.log_emitted.emit("INFO", f"通道 {channel} {query}录像查询 {elapsed:.0f} ms（排队 {(entered-submitted)*1000:.0f} ms），共 {len(found)} 段")
                if kind == "month":
                    # The calendar only needs dates; build them on the worker and avoid
                    # transferring and sorting a potentially large month result set.
                    days = {day for day in previous.days if day < start.date()} if previous else set()
                    for segment in found:
                        if token.is_set():
                            return
                        first = max(segment.start_time, start).date()
                        last = min(segment.stop_time, end).date()
                        days.update(first + timedelta(days=n) for n in range((last - first).days + 1))
                    entry = _MonthEntry(days, end.date(), time.monotonic(),
                                        previous.full_scan if previous else submitted)
                    self._search_finished.emit(kind, token, key, entry, "")
                    return
                result = sorted(found, key=lambda segment: segment.start_time)
                self._search_finished.emit(kind, token, key, result, "")
            except Exception as exc:
                self._search_finished.emit(kind, token, key, None, str(exc))

        if kind == "month":
            self._search_jobs[kind] = self._search_pool.submit(run)
        else:
            self._queued_searches[kind] = user_id, run
            if not self._group_query:
                self._dispatch_days()

    def _dispatch_days(self):
        # Keep blocked devices out of the pool. Prefer a recorder without a running query.
        active = Counter(self._running_days.values())
        capacity = getattr(self.sdk, "day_capacity", None)
        while self._queued_searches and len(self._running_days) < 4:
            candidates = [kind for kind, (user, _) in self._queued_searches.items()
                          if active[user] < (capacity(user) if callable(capacity) else 2)]
            if not candidates:
                return
            kind = min(candidates, key=lambda k: active[self._queued_searches[k][0]])
            user, run = self._queued_searches.pop(kind)
            self._running_days[kind] = user
            active[user] += 1
            self._search_jobs[kind] = self._search_pool.submit(run)

    def _start_day_query(self) -> None:
        self._day_timer.stop()
        if not self._desired_query:
            self._pending_day_cache = None
            return
        if "day" in self._inflight:
            return
        cached, self._pending_day_cache = self._pending_day_cache, None
        if not self._group_playing:
            if cached is not None:
                self._apply_day_result(self._desired_query, cached, "")
            else:
                self._submit_search("day", self._desired_query)
            return
        self._group_query = True
        # Enqueue the anchor first, then distribute the remaining capacity.
        ready = []
        anchor = self._desired_query
        refs = sorted(self._playback_channels, key=lambda ref: self._key_for(ref) != anchor[:3])
        for i, ref in enumerate(refs):
            camera = self._key_for(ref)
            if not camera:
                continue
            key = (*camera, *anchor[-2:])
            found = cached if key == anchor else self._cached_range(key)
            if found is None:
                self._submit_search("day" if key == anchor else f"aux:{i}", key)
            else:
                ready.append((key, found))
        self._dispatch_days()
        for key, found in ready:
            self._accept_group_day(key, found, "", cached=True)
        if ready:
            self._show_group_results()

    def _covered(self, ref, target):
        ranges = self._channel_ranges.get(ref)
        if ranges is None:
            return True
        i = bisect_right(ranges, (target, datetime.max)) - 1
        return i >= 0 and target < ranges[i][1]

    def _coverage_bands(self):
        changes = {}
        for ranges in self._channel_ranges.values():
            for first, last in ranges:
                changes[first] = changes.get(first, 0) + 1
                changes[last] = changes.get(last, 0) - 1
        previous, count = None, 0
        bands = []
        for point, delta in sorted(changes.items()):
            if count:
                bands.append((previous, point, count == len(self._playback_channels)))
            count += delta
            previous = point
        return bands

    def _accept_group_day(self, key, segments, error, *, cached=False):
        ref = key[0], key[2]
        anchor = self._desired_query
        if not anchor or key[-2:] != anchor[-2:] or self._key_for(ref) != key[:3]:
            return
        start, end = anchor[-2:]
        if error:
            # A failed index query is not proof that the camera has no footage.
            self._day_errors[ref] = error
            self.log_emitted.emit("WARN", f"通道 {key[2]} 录像查询失败：{error}")
        else:
            self._day_by_channel[ref] = [
                seg for seg in segments if seg.stop_time > start and seg.start_time < end
            ]
            self._channel_ranges[ref] = _merged_ranges(self._day_by_channel[ref], start, end)
        if cached:
            return
        # Coalesce simultaneous replies. A slow recorder cannot hold up initial playback.
        if any(k != "month" for k in self._inflight):
            if not self._group_timer.isActive():
                self._group_timer.start()
        else:
            self._show_group_results()

    def _show_group_results(self):
        self._group_timer.stop()
        anchor = self._desired_query
        if self._closing or not self._active or not anchor or not self._group_query:
            return
        combined = sorted((s for rows in self._day_by_channel.values() for s in rows),
                          key=lambda s: s.start_time)
        if not combined:
            if self._result_query == anchor and self._active_play_start:
                self._populate_segments([])
                if self._current_time and self._seek_pending is None:
                    self._align_gaps(self._current_time)
                return
            if not any(k != "month" for k in self._inflight):
                self._apply_day_result(anchor, [], next(iter(self._day_errors.values()), ""))
            return
        if self._result_query != anchor:
            # A camera without any recording in this range cannot drive the clock.
            ref = anchor[0], anchor[2]
            if self._day_by_channel.get(ref) == [] or ref in self._day_errors:
                replacement = next((r for r in self._playback_channels
                                    if self._day_by_channel.get(r) and self._key_for(r)), None)
                if replacement:
                    self._selected_device, self._selected_channel = replacement
                    anchor = self._desired_query = (*self._key_for(replacement), *anchor[-2:])
                    if self._restore:
                        self._restore.camera = anchor[:3]
                    self._schedule_search(refresh=True)
            self._apply_day_result(anchor, combined, "")
        else:
            # Late searches extend the timeline without resetting a user's seek or pause.
            self._populate_segments(combined)
            if self._active_play_start and self._current_time and self._seek_pending is None:
                self._align_gaps(self._current_time)

    def _align_gaps(self, target):
        if not self._group_playing or not self._day_by_channel:
            return
        for tile in (self._primary_tile, *self._secondary_tiles):
            if not tile.channel:
                continue
            if not self._covered(tile.channel, target):
                if tile not in self._gap_tiles:
                    label = "该时段无录像" if self._day_by_channel.get(tile.channel) else "所选时段没有录像"
                    self._stop_tile(tile, label)
                    if tile is self._primary_tile:
                        self.cap_btn.setEnabled(False)
                    tile.retry_due = None
                    self._gap_tiles.add(tile)
            elif tile in self._gap_tiles and tile.retry_due is None:
                self._gap_tiles.discard(tile)
                if tile not in self._streams:
                    self._start_tile(tile, start=target)

    def _request_month(self) -> None:
        camera = self._camera_key()
        if camera is None:
            self._desired_month = None
            self.calendar.set_recorded_dates(set())
            self.calendar_status.setText("蓝点表示当天有录像")
            return
        first = date(self.calendar.yearShown(), self.calendar.monthShown(), 1)
        next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        start = datetime.combine(first, dt_time())
        end = datetime.combine(next_month - timedelta(days=1), dt_time(23, 59, 59))
        if self._desired_month != (*camera, start, end):
            self._cancel_search("month")
        self._desired_month = (*camera, start, end)
        cached = self._month_cache.get(self._desired_month)
        now, today = time.monotonic(), date.today()
        if first > today:
            self._show_month_dates(set())
            return
        if cached and cached.fresh(today, end.date(), now):
            self._month_cache.move_to_end(self._desired_month)
            self._show_month_dates(cached.days)
            return
        if cached:
            self._show_month_dates(cached.days)
        self.calendar_status.setText("正在查找本月有录像的日期…")
        if self._day_timer.isActive() or any(k != "month" for k in self._inflight):
            # Let the day query finish first: it gates first-frame latency, while
            # the month scan only decorates the calendar.
            self._month_timer.start(250)
            return
        if not cached:
            self.calendar.set_recorded_dates(set())
        previous = cached if cached and now - cached.full_scan < 1800 and cached.through <= today else None
        self._submit_search("month", self._desired_month, previous=previous)

    def _show_month_dates(self, days: set[date]) -> None:
        dates = set(days)
        if self._segments and self._result_query and self._result_query[:3] == self._camera_key():
            dates.add(self.calendar.selectedDate().toPython())
        self.calendar.set_recorded_dates(dates)
        self.calendar_status.setText("蓝点表示当天有录像")

    def _on_search_finished(self, kind: str, token: threading.Event, key: tuple, result: object, error: str) -> None:
        if self._closing or self._inflight.get(kind) is not token:
            return
        self._inflight.pop(kind)
        self._search_jobs.pop(kind, None)
        if kind == "month":
            if error:
                if key == self._desired_month:
                    self.calendar_status.setText("整月标记不可用，可选日期查询")
            else:
                if len(self._month_cache) >= 64 and key not in self._month_cache:
                    self._month_cache.popitem(last=False)
                self._month_cache[key] = result
                self._month_cache.move_to_end(key)
                if key == self._desired_month:
                    self._show_month_dates(result.days)
            if key != self._desired_month:
                self._request_month()
            return

        self._running_days.pop(kind, None)
        self._dispatch_days()
        segments = list(result or [])
        if not error:
            if key not in self._day_cache and len(self._day_cache) >= 32:
                self._day_cache.popitem(last=False)
            self._day_cache[key] = (time.monotonic(), segments)
            self._day_cache.move_to_end(key)
        if self._group_query:
            self._accept_group_day(key, segments, error)
        else:
            self._apply_day_result(key, segments, error)

    def _apply_day_result(self, key: tuple, segments: list[RecordSegment], error: str) -> None:
        if key != self._desired_query or self._closing:
            return
        self._pending_day_cache = None
        _, _, channel, start, end = key
        intervals = [seg for seg in segments if seg.stop_time > start and seg.start_time < end]
        if (error or not intervals) and not self._group_query and not self._single_view and not self._user_stopped:
            self._unavailable_day_channels[key[0], channel] = "录像查询失败" if error else "所选时段没有录像"
            next_channel = next(
                (ref for ref in self._playback_channels if ref not in self._unavailable_day_channels and self._key_for(ref)), None,
            )
            if next_channel is not None:
                if error:
                    self.log_emitted.emit("WARN", f"通道 {channel} 查询录像失败：{error}")
                self._selected_device, self._selected_channel = next_channel
                if self._restore:
                    self._restore.camera = self._camera_key()
                self._schedule_search(try_next_channel=True)
                return
        if error:
            self.seg_count_label.setText("查询失败")
            self.video_placeholder.setText("录像查询失败")
            self.osd_label.setText(f"查询失败 · {error}")
            self.log_emitted.emit("ERROR", f"查询录像失败：{error}")
            return
        self._result_query = key
        self._populate_segments(intervals)
        if intervals:
            cached = self._month_cache.get(self._desired_month)
            self._show_month_dates(cached.days if cached else set())
            last_recording_end = max(segment.stop_time for segment in intervals)
            if self._user_stopped:
                self.osd_label.setText("回放已停止")
                self.video_placeholder.setText("回放已停止")
                return
            restore, self._restore = self._restore, None
            if restore and restore.camera[::2] == key[:3:2]:
                stop = min(end, restore.end, last_recording_end)
                target = next((max(restore.position, s.start_time) for s in intervals
                               if max(restore.position, s.start_time) < min(stop, s.stop_time)), None)
                if target is None:
                    self.video_placeholder.setText("当前位置之后没有可用录像")
                    self.osd_label.setText("请在时间轴选择其他时刻")
                    return
                self._start_playback_range(target, stop, speed=restore.speed, paused=restore.paused)
            else:
                self._start_playback_range(max(start, intervals[0].start_time),
                                           end if self._group_playing else min(end, last_recording_end))
        else:
            self.osd_label.setText("所选时段没有录像")
            self.video_placeholder.setText("所选时段没有录像")

    def _populate_segments(self, segments: list[RecordSegment]) -> None:
        self._segments = segments
        self._segments_dirty = True
        self._seek_ranges = _merged_ranges(segments, *self._result_query[-2:]) if self._result_query else []
        self.timeline.set_data(self.calendar.selectedDate().toPython(), segments, self._coverage_bands())
        self.seek_time.setEnabled(bool(segments))
        if not any(t.handle >= 0 for t in self._streams):
            self.pause_btn.setText("播放")
            self.pause_btn.setIcon(icon("play-circle"))
            self.pause_btn.setEnabled(bool(segments))
        self.seg_count_label.setText(f"共找到 {len(segments)} 条录像片段（双击直接回放）")
        if self.details_btn.isChecked():
            self._fill_segment_table()

    def _on_details_toggled(self, checked: bool) -> None:
        self.transport_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if checked else QBoxLayout.Direction.LeftToRight)
        self.details_pane.setVisible(checked)
        if checked and self._segments_dirty:
            self._fill_segment_table()

    def _fill_segment_table(self) -> None:
        segments = self._segments
        self._segments_dirty = False
        table = self.seg_table
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(len(segments))
            for row, seg in enumerate(segments):
                s_item = QTableWidgetItem(seg.start_time.strftime("%H:%M:%S"))
                e_item = QTableWidgetItem(seg.stop_time.strftime("%H:%M:%S"))
                mb = seg.file_size / (1024 * 1024)
                sz_item = QTableWidgetItem(f"{mb:.1f} MB")
                sz_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(row, 0, s_item)
                table.setItem(row, 1, e_item)
                table.setItem(row, 2, sz_item)
        finally:
            table.setUpdatesEnabled(True)

    def _on_segment_double_clicked(self, item: QTableWidgetItem) -> None:
        row = item.row()
        if 0 <= row < len(self._segments):
            seg = self._segments[row]
            if self._result_query:
                start, end = self._result_query[-2:]
                self._start_playback_range(max(start, seg.start_time), min(end, seg.stop_time))

    def _start_playback_range(
        self, start_dt: datetime, stop_dt: datetime, *, resume: _PlaybackResume | None = None,
        speed: float = 1, paused: bool = False,
    ) -> bool:
        camera = self._camera_key()
        if self._closing or camera is None or stop_dt <= start_dt:
            return False

        self.stop_playback()
        self._user_stopped = False
        self._restore = None
        self._active_play_start = start_dt
        self._active_play_end = stop_dt
        self._resume = resume
        self._speed, self._is_paused = speed, paused
        self._update_speed_buttons()
        self._set_play_time(start_dt)
        self.osd_label.setText(f"正在定位回放 · {start_dt:%H:%M:%S}")
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._next_group_clock = 0.0
        self._start_stream(self._primary_tile, camera, start_dt, stop_dt)
        # Each surface waits only for its own previous native handle.
        self._tile_start_time = start_dt
        self._start_secondary_tiles()
        if self._group_playing and not self._streams and self._gap_tiles:
            self._osd_timer.start()
        return True

    def _set_play_time(self, target: datetime) -> None:
        self._current_time = target
        self.timeline.set_cursor_time(target)
        self.osd_label.setText(target.strftime("%Y-%m-%d  %H:%M:%S"))
        if not self.seek_time.hasFocus():
            self._update_seek_editor(target)

    def _update_seek_editor(self, target: datetime) -> None:
        self.seek_time.blockSignals(True)
        self.seek_time.setTime(QTime(target.hour, target.minute, target.second))
        self.seek_time.blockSignals(False)

    def _on_timeline_seek(self, target_dt: datetime, *, backwards: bool = False) -> None:
        if not self._segments or self._result_query is None:
            return
        start, end = self._result_query[-2:]
        target_dt = min(max(target_dt, start), end - timedelta(seconds=1))
        ranges = self._seek_ranges or _merged_ranges(self._segments, start, end)
        if not ranges:
            return
        pending_indexes = self._group_query and any(k != "month" for k in self._inflight)
        if not pending_indexes and not any(first <= target_dt < last for first, last in ranges):
            candidates = [first for first, _ in ranges if first >= target_dt]
            previous = [last - timedelta(seconds=1) for _, last in ranges if last <= target_dt]
            if previous and (backwards or not candidates):
                target_dt = max(previous)
            elif candidates:
                target_dt = min(candidates)

        stop = end if self._group_playing else max(last for _, last in ranges)
        if self._group_playing and self._day_by_channel:
            # Crossing a gap changes which windows can play. Keep unrelated handles.
            for tile in tuple(self._streams):
                if not self._covered(tile.channel, target_dt):
                    label = "该时段无录像" if self._day_by_channel.get(tile.channel) else "所选时段没有录像"
                    self._stop_tile(tile, label)
                    if tile is self._primary_tile:
                        self.cap_btn.setEnabled(False)
                    tile.retry_due = None
                    self._gap_tiles.add(tile)
        # A replacement waiting behind native stop calls has no handle to seek.
        # Cancel it now, before the worker can start the obsolete time range.
        can_seek = any(t.handle >= 0 for t in self._streams) or not self._camera_key()
        if self._streams and can_seek and self._active_play_start <= target_dt < self._active_play_end:
            self._seek_playback(target_dt, stop)
        else:
            self._start_playback_range(target_dt, stop, speed=self._speed, paused=self._is_paused)
            self._update_seek_editor(target_dt)

    def _seek_playback(self, target: datetime, end: datetime) -> None:
        self._next_group_clock = 0.0
        primary = self._streams.get(self._primary_tile)
        streams = tuple(self._streams.items())
        opening = {id(request) for tile, request in streams if tile.handle < 0
                   and (request.starting is None or not request.starting.done())}
        if self._seek_pending is not None:
            self._seek_pending.set()
        self._poll_generation += 1
        pending = self._seek_pending = threading.Event()
        self._sync_audio()
        self._tile_timer.stop()
        self._set_play_time(target)
        self._update_seek_editor(target)
        self.osd_label.setText(f"正在定位回放 · {target:%H:%M:%S}")

        def seek(item):
            tile, request = item
            if pending.is_set() or request.cancelled.is_set():
                return None
            if id(request) in opening or request.handle < 0 or not request.start <= target < request.end:
                return item
            try:
                self.sdk.playback_seek_time(request.handle, target)
            except Exception as exc:
                if not isinstance(exc, NotImplementedError):
                    self.log_emitted.emit("WARN", f"通道 {request.camera[2]} 重新定位回放：{exc}")
                return item

        def finished(results, error) -> None:
            if self._seek_pending is not pending:
                return
            self._seek_pending = None
            self._sync_audio()
            if self._streams.get(self._primary_tile) is not primary and not self._group_playing:
                return
            failures = list(filter(None, results or ()))
            if self._camera_key() and (error is not None or len(failures) == len(streams)):
                self._start_playback_range(target, end, speed=self._speed, paused=self._is_paused)
                return
            self._resume = None
            self._set_play_time(target)
            for tile, request in failures:
                if self._streams.get(tile) is not request:
                    continue
                self._stop_tile(tile)
                if tile is self._primary_tile:
                    self._active_play_start = target
                    self._start_stream(tile, request.camera, target, end)
                else:
                    self._start_tile(tile, start=target)
            self._align_gaps(target)
            self._queue_secondary_playback(start=target)

        submitted = time.monotonic()

        def latest():
            if pending.is_set():
                return []
            return self._run_tiles(seek, streams)

        def report(results, error):
            if self._seek_pending is pending:
                self.log_emitted.emit("INFO", f"回放定位指令完成 {(time.monotonic()-submitted)*1000:.0f} ms")
            finished(results, error)

        self._submit_playback(latest, report)

    def _skip_seconds(self, seconds: int) -> None:
        if self._current_time is not None:
            self._on_timeline_seek(self._current_time + timedelta(seconds=seconds), backwards=seconds < 0)

    def stop_by_user(self, device_id: str | None = None) -> None:
        if device_id and self._mixed and not self._single_view:
            for tile in tuple(self._streams):
                if tile.channel and tile.channel[0] == device_id:
                    self._stop_tile(tile, "已断开录像机")
            return
        if device_id is not None and self._selected_device != device_id:
            return
        self._user_stopped = True
        self._restore = None
        self.stop_playback()

    def _on_stop_clicked(self) -> None:
        self.stop_by_user()
        self.osd_label.setText("回放已停止")
        self.video_placeholder.setText("回放已停止")

    def _on_pause_clicked(self) -> None:
        if not any(tile.handle >= 0 for tile in self._streams):
            if self._segments and self._result_query:
                self._on_timeline_seek(self._current_time or self._result_query[-2])
            return
        command = NET_DVR_PLAYRESTART if self._is_paused else NET_DVR_PLAYPAUSE
        self._send_controls((command,))

    def _update_pause_button(self) -> None:
        self.pause_btn.setText("继续" if self._is_paused else "暂停")
        self.pause_btn.setIcon(icon("play-circle" if self._is_paused else "pause"))

    def _send_controls(self, commands: tuple[int, ...]) -> None:
        if self._control_pending is not None:
            return
        streams = tuple((tile, req) for tile, req in self._streams.items() if tile.handle >= 0)
        primary = next(((tile, stream) for tile, stream in streams if tile.handle >= 0), None)
        if primary is None:
            return
        self._poll_generation += 1
        pending = self._control_pending = object()
        self._sync_audio()
        _, anchor = primary

        def control():
            applied, failures = [], []
            if anchor.cancelled.is_set():
                return applied, failures
            for command in commands:
                try:
                    self.sdk.playback_control(anchor.handle, command)
                except Exception as exc:
                    failures.append((*primary, exc))
                    break
                applied.append(command)

            def apply_secondary(item):
                tile, request = item
                try:
                    for command in applied:
                        if request.cancelled.is_set():
                            break
                        self.sdk.playback_control(request.handle, command)
                except Exception as exc:
                    return tile, request, exc

            secondary = [(tile, request) for tile, request in streams
                         if request is not anchor and request.handle >= 0]
            if applied:
                failures.extend(filter(None, self._run_tiles(apply_secondary, secondary)))
            return applied, failures

        def finished(result, error) -> None:
            if self._control_pending is not pending:
                return
            self._control_pending = None
            if error is not None:
                self._sync_audio()
                self.log_emitted.emit("WARN", f"回放控制失败：{error}")
                return
            applied, failures = result
            for command in applied:
                if command == NET_DVR_PLAYNORMAL:
                    self._speed = 1
                elif command == NET_DVR_PLAYFAST:
                    self._speed *= 2
                elif command == NET_DVR_PLAYSLOW:
                    self._speed = 0.5
                else:
                    self._is_paused = command == NET_DVR_PLAYPAUSE
            self._sync_audio()
            self._update_pause_button()
            self._update_speed_buttons()
            for tile, request, error in failures:
                if self._streams.get(tile) is request:
                    if request is anchor:
                        self.osd_label.setText(f"回放控制失败 · {error}")
                    else:
                        self._stop_tile(tile, "回放控制失败")
                    self.log_emitted.emit("WARN", f"回放控制失败：{error}")

        self._submit_playback(control, finished)

    @staticmethod
    def _speed_commands(speed: float):
        if speed == 0.5:
            return (NET_DVR_PLAYSLOW,)
        if speed not in (1, 2, 4, 8, 16, 32):
            raise ValueError("不支持的回放速度")
        return (NET_DVR_PLAYFAST,) * (int(speed).bit_length() - 1)

    def _set_speed(self, speed: float) -> None:
        if speed != self._speed:
            self._send_controls((NET_DVR_PLAYNORMAL,) + self._speed_commands(speed))

    def _update_speed_buttons(self) -> None:
        for speed, button in self.speed_buttons.items():
            button.setProperty("accent", speed == self._speed)
            button.style().unpolish(button)
            button.style().polish(button)

    def _poll_osd_time(self) -> None:
        if self._closing or self._seek_pending is not None or self._control_pending is not None:
            return
        now = time.monotonic()
        for tile in (self._primary_tile, *self._secondary_tiles):
            if tile.retry_due is not None and now >= tile.retry_due:
                tile.retry_due = None
                tile.retry_attempts += 1
                if not self._start_tile(tile):
                    self._retry_tile(tile, "续播失败")
        streams = [(tile, request) for tile, request in self._streams.items() if tile.handle >= 0]
        if not streams:
            self._finish_playback_if_idle()
            return
        generation = self._poll_generation
        try_status = getattr(self.sdk, "try_playback_status", None)
        primary = self._primary_tile
        grouped = self._group_playing
        now = time.monotonic()
        read_all_times = grouped and (self._mixed or primary.handle < 0 or now >= self._next_group_clock)
        if read_all_times:
            self._next_group_clock = now + 2.0

        def read_status(item):
            tile, request = item
            if request.cancelled.is_set():
                return None
            try:
                if callable(try_status):
                    result = try_status(request.handle, tile is primary or read_all_times, grouped)
                    return (tile, request, *result, "") if result is not None else None
                progress = self.sdk.playback_progress(request.handle)
                position = None
                if (tile is primary or read_all_times) and 0 <= progress < 100:
                    try:
                        position = self.sdk.playback_osd_time(request.handle)
                    except Exception:
                        if not grouped:
                            raise
                return tile, request, progress, position, ""
            except Exception as exc:
                return tile, request, 200, None, str(exc)

        def finished(statuses, error) -> None:
            if generation != self._poll_generation or self._seek_pending is not None:
                return
            if error is not None:
                self.log_emitted.emit("WARN", f"读取回放状态失败：{error}")
                return
            now = time.monotonic()
            for tile, request, progress, position, _, began in statuses:
                if self._streams.get(tile) is request and 0 <= progress < 100 and position is not None:
                    request.sample = (generation, began, position)
            for tile, request, progress, _, error, _ in statuses:
                if self._streams.get(tile) is not request:
                    continue
                if 0 <= progress < 100 and tile.healthy_since is not None and time.monotonic() - tile.healthy_since >= 10:
                    tile.retry_attempts = 0
                if progress < 0 or progress > 100:
                    reason = error or f"SDK 回放状态 {progress}"
                    if tile is self._primary_tile and not grouped:
                        self._on_playback_interrupted(reason)
                        return
                    self._retry_tile(tile, reason)
                elif progress == 100:
                    self._stop_tile(tile, "回放已结束")
                    if grouped and self._current_time and any(
                            first > self._current_time for first, _ in self._channel_ranges.get(tile.channel, ())):
                        self._gap_tiles.add(tile)
                    if tile is self._primary_tile:
                        self.cap_btn.setEnabled(False)
                        self.osd_label.setText("主画面回放已结束")
            self._apply_clock_samples(primary, grouped, generation, now)
            self._finish_playback_if_idle()

        self._poll_devices(streams, read_status, finished, primary=primary)

    def _apply_clock_samples(self, primary, grouped, generation, now):
        # A delayed OSD result cannot move the clock or trigger a stale seek.
        fresh = {tile: r for tile, r in self._streams.items()
                 if r.sample and r.sample[0] == generation and now - r.sample[1] <= 1.0}
        if not fresh:
            return
        # Give a pending primary one timer tick before taking a secondary
        # clock. A slightly faster secondary must not stop a primary at a gap.
        active = self._streams.get(primary)
        if active is not None:
            if primary in fresh:
                active.clock_wait_since = None
            elif active.camera[0] in self._poll_pending:
                if active.clock_wait_since is None:
                    active.clock_wait_since = now
                if now - active.clock_wait_since < .5:
                    return
        clock = primary if primary in fresh else next(iter(fresh))
        _, sampled, reference = fresh[clock].sample
        self._set_play_time(reference)
        if clock is primary and self._resume and reference >= self._resume.position + timedelta(seconds=10):
            self._resume = None
        if not grouped or self._control_pending is not None:
            return
        self._align_gaps(reference)
        for tile, request in fresh.items():
            if tile is clock or self._streams.get(tile) is not request:
                continue
            _, stamp, position = request.sample
            if stamp <= request.compared_at or abs(stamp - sampled) > .25:
                continue
            request.compared_at = stamp
            delta = abs((position - reference).total_seconds())
            drift = (not self._is_paused and request.start <= reference < request.end
                     and delta > max(3, self._speed))
            request.drift_count = request.drift_count + 1 if drift else 0
            if request.drift_count >= 3 and now - tile.corrected_at >= 15:
                request.drift_count = 0
                tile.corrected_at = now
                self._correct_drift(tile, request, reference)

    def _correct_drift(self, tile, request, target):
        def seek():
            if not request.cancelled.is_set():
                self.sdk.playback_seek_time(request.handle, target)

        def finished(_, error):
            if error and self._streams.get(tile) is request and not self._seek_pending:
                self._stop_tile(tile)
                self._start_tile(tile, start=self._current_time or target)

        self._submit_playback(seek, finished)

    def _finish_playback_if_idle(self) -> None:
        if (self._active_play_start is not None and not self._streams and not self._export_holds
                and not self._tile_timer.isActive()
                and not any(tile.retry_due is not None for tile in (self._primary_tile, *self._secondary_tiles))):
            if (self._group_playing and self._gap_tiles and self._current_time and self._active
                    and not self._closing and not self._user_stopped and not self._seek_pending):
                if any(k != "month" for k in self._inflight):
                    return
                target = min((first for tile in self._gap_tiles if self._key_for(tile.channel)
                              for first, _ in self._channel_ranges.get(tile.channel, ())
                              if self._current_time < first < self._active_play_end), default=None)
                if target:
                    skipped = target - self._current_time
                    self._set_play_time(target)
                    self._tile_start_time = target
                    self._align_gaps(target)
                    if self._streams:
                        self.osd_label.setText(f"已跳过录像空档 · {target:%H:%M:%S}")
                        self.log_emitted.emit("INFO", f"多路回放跳过录像空档 {skipped}，继续播放 {target:%H:%M:%S}")
                        return
            self.stop_playback()
            self.osd_label.setText("回放已结束")
            self.video_placeholder.setText("回放已结束")

    def _retry_tile(self, tile: PlaybackTile, reason: str) -> None:
        self.log_emitted.emit("WARN", f"分屏回放中断 [{tile.caption.text()}]：{reason}")
        if tile.retry_attempts >= len(self.RETRY_DELAYS):
            self._stop_tile(tile, "回放中断，双击手动播放")
            return
        tile.retry_due = time.monotonic() + self.RETRY_DELAYS[tile.retry_attempts]
        self._stop_tile(tile, "回放中断，正在准备续播…")

    def _on_playback_interrupted(self, reason: str) -> None:
        camera = self._camera_key()
        start, end = self._active_play_start, self._active_play_end
        position = self._current_time or start
        if camera and start and end and position:
            position = max(start, min(position, end - timedelta(seconds=1)))
            attempts = self._resume.attempts if self._resume else 0
            resume = _PlaybackResume(camera, position, end, self._speed, self._is_paused, attempts)
            self.stop_playback()
            self._schedule_resume(resume, reason)
        else:
            self.stop_playback()
            self.osd_label.setText("设备回放中断")
            self.video_placeholder.setText("设备回放中断")
            self.log_emitted.emit("WARN", f"设备回放中断：{reason}")

    def _schedule_resume(self, resume: _PlaybackResume, reason: str) -> None:
        self._set_play_time(resume.position)
        if resume.attempts < len(self.RETRY_DELAYS):
            delay = self.RETRY_DELAYS[resume.attempts]
            self._resume = resume
            self._resume_timer.start(delay * 1000)
            self.stop_btn.setEnabled(True)
            message = f"回放中断，{delay} 秒后续播"
        else:
            message = "回放中断，点击播放可从中断处重试"
        self.osd_label.setText(message)
        self.video_placeholder.setText(message)
        self.log_emitted.emit("WARN", f"{message} · 录像时间 {resume.position:%Y-%m-%d %H:%M:%S} · {reason}")

    def _retry_playback(self) -> None:
        resume = self._resume
        if resume is None or self._camera_key() != resume.camera:
            self.stop_playback()
            return
        resume.attempts += 1
        if not self._start_playback_range(
            resume.position, resume.end, resume=resume, speed=resume.speed, paused=resume.paused,
        ):
            self._schedule_resume(resume, "重新取流失败")
        else:
            self._update_seek_editor(resume.position)

    def _on_capture_playback(self) -> None:
        if self.level < Level.EXPORT:
            return
        tile = self._zoom_aux or self._primary_tile
        if tile.handle < 0:
            return
        request = self._streams[tile]
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        recorded = self._current_time.strftime("%Y%m%d_%H%M%S") if self._current_time else "unknown"
        out_path = self.capture_dir / f"playback_CH{request.camera[2]}_{recorded}_{ts}.bmp"

        def capture() -> bool:
            if request.cancelled.is_set():
                return False
            if self.level < Level.EXPORT or (self.channel_guard and not self.channel_guard(*request.camera)):
                return False
            self.sdk.capture_playback_bmp(request.handle, out_path)
            return True

        def finished(saved, error) -> None:
            if error is not None:
                self.log_emitted.emit("ERROR", f"回放抓图失败：{error}")
            elif saved:
                self.log_emitted.emit("INFO", f"回放抓图已保存：{out_path}")

        self._submit_playback(capture, finished)

    def stop_playback(self) -> None:
        self._poll_generation += 1
        self._resume_timer.stop()
        self._resume = None
        self._osd_timer.stop()
        if self._seek_pending is not None:
            self._seek_pending.set()
            self._seek_pending = None
        self._control_pending = None
        self._gap_tiles.clear()
        self._stop_secondary_playback(include_primary=True)
        self._is_paused = False
        self._current_time = None
        self._active_play_start = None
        self._active_play_end = None
        self._speed = 1
        self._set_transport_enabled(False)
        self._update_speed_buttons()
        self.pause_btn.setText("播放")
        self.pause_btn.setIcon(icon("play-circle"))
        self.timeline.set_cursor_time(None)

    def _set_transport_enabled(self, playing: bool) -> None:
        self.pause_btn.setEnabled(playing or bool(self._segments))
        for btn in (self.stop_btn, self.back_btn, self.forward_btn, self.cap_btn, *self.speed_buttons.values()):
            btn.setEnabled(playing)

    def _export_range(self) -> tuple[datetime, datetime]:
        return (self._combine_selected_date(self.query_start_time.time()),
                self._combine_selected_date(self.query_end_time.time()))

    def _remember_export(self, directory: Path) -> None:
        self.export_dir = directory
        self.export_btn.setToolTip(f"上次保存位置：{self.export_dir}")

    def _check_export_connection(self, device, user):
        if not self._closing and self.device_manager.get_session(device).user_id == user:
            self.device_manager.refresh_connections({device})

    def _release_for_export(self, release):
        # A paused SDK stream still owns its channel. Retire just the matching handle.
        tile = next((t for t, r in self._streams.items() if r.camera == release.camera), None)
        if (tile is None or self._closing or not self._active or release.finished.is_set()
                or self._seek_pending or self._control_pending):
            release.ready.set()
            return
        self.log_emitted.emit("INFO", f"大华下载占用冲突，暂时释放回放 · {tile.caption.text()}")
        self._stop_tile(tile, "正在导出此通道，下载结束后恢复回放")
        self._export_holds[tile] = release
        # The coordinator waits on this surface's stop fence without blocking Qt.
        self._submit_playback(release.ready.set, surface=tile)

    def _restore_after_export(self, release):
        tile = next((t for t, hold in self._export_holds.items() if hold is release), None)
        if tile is None:
            return
        del self._export_holds[tile]
        if (self._closing or self._user_stopped or not self._active_play_start
                or self._key_for(tile.channel) != release.camera or tile in self._streams
                or self.device_manager.get_session(release.camera[0]).user_id != release.camera[1]):
            return
        if self._start_tile(tile):
            self.log_emitted.emit("INFO", f"通道下载结束，恢复回放 · {tile.caption.text()}")

    def _on_export_clicked(self) -> None:
        if self.level < Level.EXPORT:
            return
        start, end = self._export_range()
        sources = {}
        if self._mixed:
            labels = []
            for index, (ref, label, *_) in enumerate(self._camera_entries()):
                device, number = ref
                session = self.device_manager.get_session(device)
                user = session.user_id if session.status == "online" and self._key_for(ref) else -1
                sources[index] = (device, user, number, self._devices[device].name)
                labels.append(label)
            active = next((row for row in sources.values() if row[1] >= 0), None)
            if not active:
                return
            dev_id, user_id = active[:2]
            channel_no, camera_label = 0, labels[0]
            additional_channels = tuple(enumerate(labels[1:], 1))
        else:
            selection = self._selected_device_channel()
            if not selection:
                return
            dev_id, channel_no, device_name, channel_name = selection
            session = self.device_manager.get_session(dev_id)
            if session.status != "online" or session.user_id < 0:
                return
            user_id = session.user_id
            camera_label = f"{device_name} · {channel_name}"
            additional_channels = tuple(
                (number, f"{device_name} · {label}")
                for (_, number), label, *_ in self._camera_entries() if number != channel_no
            )
        dialog = ExportDialog(
            self.sdk, user_id, channel_no, camera_label,
            start, end, self.export_dir, self.window(), additional_channels=additional_channels,
            download_workers=self.download_workers, sources=sources,
        )
        dialog.split.setCurrentIndex(dialog.split.findData(self.split_minutes))
        if self._single_view and additional_channels:
            focus = self._zoom_aux.channel if self._zoom_aux else (self._selected_device, self._selected_channel)
            for key, check in dialog.channel_checks.items():
                ref = (sources[key][0], sources[key][2]) if sources else (dev_id, key)
                check.setChecked(ref == focus and (not sources or sources[key][1] >= 0))
        dialog.center = self.exports
        dialog.device_id = dev_id
        dialog.check_connection.connect(self._check_export_connection)
        dialog.release_requested.connect(self._release_for_export)
        dialog.release_finished.connect(self._restore_after_export)
        dialog.log_emitted.connect(self.log_emitted)
        dialog.exec()
        if dialog.output_path is not None and not dialog._running:
            message = f"已导出 {dialog.output_count} 路录像" if additional_channels else f"已导出 {dialog.output_path.name}"
            self.osd_label.setText(message)
        if dialog.future is None and not self.exports.contains(dialog):
            dialog.deleteLater()
