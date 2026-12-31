from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from PySide6.QtCore import QEvent, QMimeData, Qt, QTimer, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStackedLayout,
    QVBoxLayout,
    QWidget,
)

from app.config import (
    AUTO_STREAM, DEFAULT_AUTO_GRID, DEFAULT_GRID_SIZE, DEFAULT_STREAM, DEFAULT_SUBSTREAM_TIMEOUT,
    GRID_SIZES, PREVIEW_LIMITS, WallChannel,
)
from app.hcnetsdk import HikSDK, HikSDKError, NET_PLAYM4_ORDER_ERROR
from app.stream_memory import StreamMemory
from app.preview_budget import PreviewBudget
from app.preview_stats import PageStats
from app.preview_errors import BANDWIDTH, LINK_FAILED, NO_SUB
from app.layouts import Layout, grid_cells
from app.permissions import Level
from app.ui.icons import icon
from app.ui.video_surface import VideoSurface


PreviewItem = tuple[str, str, int, int, str]


@dataclass
class _PreviewRetry:
    item: PreviewItem
    stream_type: int
    attempt: int
    due: float
    stalls: int = 0
    stream_fallback: bool = False
    software_only: bool = False
    explicit_failure: bool = False


@dataclass
class _PreviewStart:
    item: PreviewItem
    stream_type: int
    retry_attempt: int
    hwnd: int
    cancelled: Event = field(default_factory=Event)
    future: Future | None = None
    handle: int = -1
    audio_future: Future | None = None
    stream_fallback: bool = False
    software_only: bool = False
    stalls: int = 0
    observed: bool = False
    ready: bool = False
    has_counter: bool = False
    fallback_counter: bool = False
    monitor_warning: bool = False
    pull_started: float = 0.0
    frame_future: Future | None = None
    next_probe: float = 0.0
    frames: int | None = None
    frame_at: float = 0.0
    recovery_seen: bool = False
    audio_flags: tuple | None = None
    stop_reason: str = "切换画面"
    explicit_failure: bool = False
    main_only: bool = False
    reduced: bool = False
    load_future: Future | None = None
    load_attempts: int = 0
    overlay_future: Future | None = None
    overlay_hidden: bool = False
    overlay_attempts: int = 0
    opened: float = 0.0
    started: float = field(default_factory=lambda: monotonic())


@dataclass
class SlotAssignment:
    device_id: str
    device_name: str
    user_id: int
    channel_no: int
    channel_name: str
    stream_type: int = 0  # 0-主码流, 1-子码流
    real_handle: int = -1


class VideoSlotWidget(QFrame):
    """Single surveillance video tile with native HWND surface and Qt header."""

    selected = Signal(int)
    double_clicked = Signal(int)
    close_requested = Signal(int)
    capture_requested = Signal(int)
    stream_toggle_requested = Signal(int)
    sound_toggle_requested = Signal(int)
    playback_requested = Signal(int)
    ptz_requested = Signal(int)

    def __init__(self, slot_index: int, parent=None):
        super().__init__(parent)
        self.slot_index = slot_index
        self.assignment: SlotAssignment | None = None
        self._is_selected = False
        self.located = False
        self._compact = False
        self._idle_error = ""
        self._sound_active = False
        self.allow_capture = True
        self._drag_origin = None
        self.setAcceptDrops(True)
        self.setMinimumSize(0, 0)

        self.setFrameShape(QFrame.Shape.Box)
        self.setObjectName("VideoSlot")
        self._apply_border()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)

        # Compact header bar (drawn purely by Qt above the native video surface)
        self.header = QWidget()
        self.header.setFixedHeight(26)
        self.header.setObjectName("VideoHeader")
        h_layout = QHBoxLayout(self.header)
        h_layout.setContentsMargins(8, 2, 4, 2)
        h_layout.setSpacing(4)

        self.title_label = QLabel(f"窗口 {slot_index + 1} · 空闲")
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setObjectName("VideoTitle")

        self.stream_btn = QPushButton(icon("swap"), "子码流")
        self.stream_btn.setFixedHeight(20)
        self.stream_btn.setStyleSheet("padding: 1px 6px; font-size: 11px;")
        self.stream_btn.setVisible(False)
        self.stream_btn.clicked.connect(lambda: self.stream_toggle_requested.emit(self.slot_index))

        self.cap_btn = QPushButton(icon("camera"), "抓图")
        self.cap_btn.setFixedHeight(20)
        self.cap_btn.setStyleSheet("padding: 1px 6px; font-size: 11px;")
        self.cap_btn.setVisible(False)
        self.cap_btn.clicked.connect(lambda: self.capture_requested.emit(self.slot_index))

        self.close_btn = QPushButton(icon("close"), "")
        self.close_btn.setAccessibleName("关闭预览")
        self.close_btn.setToolTip("关闭预览")
        self.close_btn.setFixedSize(20, 20)
        self.close_btn.setStyleSheet("padding: 0px; font-size: 13px; font-weight: bold;")
        self.close_btn.setVisible(False)
        self.close_btn.clicked.connect(lambda: self.close_requested.emit(self.slot_index))

        self.sound_badge = QLabel("有声")
        self.sound_badge.setObjectName("VideoSound")
        self.sound_badge.hide()
        h_layout.addWidget(self.title_label, 1)
        h_layout.addWidget(self.sound_badge)
        h_layout.addWidget(self.stream_btn)
        h_layout.addWidget(self.cap_btn)
        h_layout.addWidget(self.close_btn)
        layout.addWidget(self.header)

        # Video container: stacked placeholder + native HWND surface
        self.stage = QWidget()
        self.stage_stack = QStackedLayout(self.stage)
        self.stage_stack.setStackingMode(QStackedLayout.StackingMode.StackOne)

        self.placeholder = QLabel("双击添加通道，或从左侧拖入\n双击画面放大 / 还原")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setObjectName("VideoPlaceholder")

        self.surface = VideoSurface()

        self.placeholder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.stage_stack.addWidget(self.placeholder)
        self.stage_stack.addWidget(self.surface)
        self.stage_stack.setCurrentWidget(self.placeholder)

        layout.addWidget(self.stage, 1)

        self.header.installEventFilter(self)
        self.placeholder.installEventFilter(self)
        self.surface.installEventFilter(self)

        self.title_label.installEventFilter(self)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

    def _apply_border(self) -> None:
        border = "3px solid #ffcd38" if self.located else "2px solid #388bfd" if self._is_selected else None
        self.setStyleSheet(f"QFrame#VideoSlot {{ border: {border}; }}" if border else "")

    def set_located(self, active):
        self.located = active
        self._apply_border()

    def set_selected(self, selected: bool) -> None:
        self._is_selected = selected
        self._apply_border()

    def set_playing(self, assignment: SlotAssignment) -> None:
        self.assignment = assignment
        stream_text = "主码流" if assignment.stream_type == 0 else "子码流"
        self.title_label.setText(assignment.channel_name)
        self.title_label.setToolTip(f"{assignment.device_name} · {assignment.channel_name}")
        self.title_label.setStyleSheet("font-weight: 600;")
        self.stream_btn.setText(stream_text)
        self.set_compact(self._compact)
        self.stage_stack.setCurrentWidget(self.surface)

    def set_sound_active(self, active: bool) -> None:
        self._sound_active = active
        self.sound_badge.setVisible(active)

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self.header.setFixedHeight(21 if compact else 26)
        show_actions = self.assignment is not None and not compact
        for button in (self.stream_btn, self.cap_btn, self.close_btn):
            button.setVisible(show_actions and (button is not self.cap_btn or self.allow_capture))
        if self.assignment is None:
            hint = "" if compact else "双击添加通道，或从左侧拖入"
            self.placeholder.setText(self._idle_error or hint)

    def set_idle(self, error_hint: str = "") -> None:
        self.assignment = None
        self._idle_error = error_hint
        self.title_label.setText(f"窗口 {self.slot_index + 1} · 空闲")
        self.title_label.setToolTip(error_hint)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setStyleSheet("")
        self.stream_btn.setVisible(False)
        self.cap_btn.setVisible(False)
        self.close_btn.setVisible(False)
        if bool(self.placeholder.property("error")) != bool(error_hint):
            self.placeholder.setProperty("error", bool(error_hint))
            self.placeholder.style().unpolish(self.placeholder)
            self.placeholder.style().polish(self.placeholder)
        hint = "" if self._compact else "双击添加通道，或从左侧拖入"
        self.placeholder.setText(error_hint or hint)
        self.stage_stack.setCurrentWidget(self.placeholder)

    def dragEnterEvent(self, event):
        source = event.source()
        if source and source.window() is self.window() and (
                isinstance(source, VideoSlotWidget) or getattr(source, "drag_ref", None)):
            event.acceptProposedAction()

    def dropEvent(self, event):
        source = event.source()
        if not source or source.window() is not self.window():
            return
        if isinstance(source, VideoSlotWidget):
            self.parentWidget().view_action.emit(self.slot_index, "swap", source.slot_index)
        elif getattr(source, "drag_ref", None):
            self.parentWidget().view_action.emit(self.slot_index, "put", source.drag_ref)
        else:
            return
        event.acceptProposedAction()

    def eventFilter(self, watched, event) -> bool:
        etype = event.type()
        if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
        elif etype == QEvent.Type.MouseButtonRelease:
            self._drag_origin = None
        elif (etype == QEvent.Type.MouseMove and self.assignment and
              self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton
              and (event.globalPosition().toPoint() - self._drag_origin).manhattanLength() >= QApplication.startDragDistance()):
            self._drag_origin = None
            drag = QDrag(self)
            data = QMimeData()
            data.setData("application/x-quickreplay-slot", b"1")
            drag.setMimeData(data)
            drag.exec(Qt.DropAction.CopyAction)
            drag.deleteLater()
            return True
        if etype == QEvent.Type.MouseButtonPress:
            self.selected.emit(self.slot_index)
        elif etype == QEvent.Type.MouseButtonDblClick:
            self.selected.emit(self.slot_index)
            self.double_clicked.emit(self.slot_index)
            return True
        return super().eventFilter(watched, event)

    def _show_context_menu(self, pos) -> None:
        menu = QMenu(self)
        grid = self.parentWidget()
        idx = self.slot_index
        menu.addAction("添加或替换通道…", lambda: grid.view_action.emit(idx, "pick", None))
        menu.addAction("移除通道", lambda: grid.view_action.emit(idx, "remove", None))
        if grid.priority_slots and idx != grid.priority_slots[0]:
            main = grid.priority_slots[0]
            menu.addAction("设为主画面", lambda: grid.view_action.emit(main, "swap", idx))
        if self.assignment is None:
            menu.exec(self.mapToGlobal(pos))
        else:
            a = self.assignment
            grid.favorite_menu.emit(menu, WallChannel(a.device_id, a.channel_no, a.channel_name))
            menu.addSeparator()
            toggle_text = "切换为主码流（高清）" if self.assignment.stream_type == 1 else "切换为子码流（流畅）"
            listening = idx == grid.selected_slot and grid.selected_sound_state()[1]
            act_sound = menu.addAction(icon("audio-muted" if listening else "sound"),
                                       "关闭预览声音" if listening else "开启预览声音")
            act_stream = menu.addAction(icon("swap"), toggle_text)
            act_cap = menu.addAction(icon("camera"), "抓图保存")
            act_pb = menu.addAction(icon("play-circle"), "前往该通道录像回放")
            act_ptz = menu.addAction(icon("control"), "云台控制")
            act_cap.setVisible(grid.level >= Level.EXPORT)
            act_pb.setVisible(grid.level >= Level.PLAYBACK)
            act_ptz.setVisible(grid.level >= Level.ADMIN)
            menu.addSeparator()
            act_close = menu.addAction(icon("close"), "关闭当前预览")

            chosen = menu.exec(self.mapToGlobal(pos))
            if chosen == act_sound:
                self.sound_toggle_requested.emit(self.slot_index)
            elif chosen == act_stream:
                self.stream_toggle_requested.emit(self.slot_index)
            elif chosen == act_cap:
                self.capture_requested.emit(self.slot_index)
            elif chosen == act_pb:
                self.playback_requested.emit(self.slot_index)
            elif chosen == act_ptz:
                self.ptz_requested.emit(self.slot_index)
            elif chosen == act_close:
                self.close_requested.emit(self.slot_index)
        menu.deleteLater()


class VideoGridWidget(QWidget):
    """Live video wall with paging and single-camera zoom."""

    log_emitted = Signal(str, str)
    channel_clicked = Signal(str, int)
    view_action = Signal(int, str, object)
    favorite_menu = Signal(object, object)
    reception_changed = Signal()
    stream_stopped = Signal(object, bool)
    page_state_changed = Signal(str)
    sound_state_changed = Signal()
    sound_error = Signal(str)
    _audio_finished = Signal(object, object, object)
    _sound_config_checked = Signal(int, int, object)
    _preview_finished = Signal(int, object, object)
    _payload = Signal(int, object)
    _first_frame = Signal(int, object)
    playback_jump_requested = Signal(str, int)  # device_id, channel_no
    ptz_requested = Signal(str, int)
    zoom3d_requested = Signal(str, int, int, int, int, int, int)  # device_id, user_id, channel, x1,y1,x2,y2
    zoom3d_state_changed = Signal(bool)
    SUBSTREAM_START_TIMEOUT = DEFAULT_SUBSTREAM_TIMEOUT
    PREVIEW_TIMEOUT = 20
    SDK_GRACE = 12  # 10 s HCNetSDK reconnect interval plus scheduling margin.
    RETRY_DELAYS = (3, 6, 12, 24, 48, 60)
    # Device answers that usually mean "this stream cannot be opened", such as
    # receive failures, missing substream, over-bandwidth or channel errors.
    STREAM_FALLBACK_CODES = frozenset({9, 10, 23, 28, 91, 404, 800})

    def __init__(self, sdk: HikSDK, capture_dir: Path, parent=None, *, grid_size: int | Layout = DEFAULT_GRID_SIZE):
        super().__init__(parent)
        self.sdk = sdk
        self.capture_dir = capture_dir
        self.level = Level.ADMIN
        self.channel_guard = None
        self.stats = PageStats("主窗口", self.log_emitted.emit)
        self._stats_timer = QTimer(self, interval=15050, singleShot=True)
        self._stats_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._stats_timer.timeout.connect(self._update_stats)
        self._auto_grid = DEFAULT_AUTO_GRID
        self._aspect = "original"
        self._manager = None
        self._auto_hd, self._hd_limit = True, 4
        self._set_geometry(grid_size)
        self._zoomed_slot: int | None = None
        self._selected_slot = 0
        self._highlight = QTimer(self, singleShot=True)
        self._highlight.timeout.connect(self.clear_location)
        self._highlight_seconds = 3
        self._locate_priority = True
        self._zoom3d_slot: int | None = None
        self._sound_devices: set[str] = set()
        self._sound_slot: int | None = None
        self._sound_request: tuple[int, int, int] | None = None
        # Both vendors expose global sound switches. Only this worker owns the native audio state.
        self._audio_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="live-audio")
        self._audio_stream: _PreviewStart | None = None
        self._audio_finished.connect(self._on_audio_finished, Qt.ConnectionType.QueuedConnection)
        self._sound_retry = QTimer(self)
        self._sound_retry.setSingleShot(True)
        self._sound_retry.timeout.connect(self._try_open_sound)
        self._sound_config_checked.connect(self._on_sound_config_checked)
        self._default_stream = DEFAULT_STREAM
        self.memory = getattr(sdk, "stream_memory", None)
        if not isinstance(self.memory, StreamMemory):
            self.memory = StreamMemory()
        self._disabled_substreams = {}
        self._enabled_substreams = {}
        self._budget = getattr(sdk, "preview_budget", None)
        if not isinstance(self._budget, PreviewBudget):
            self._budget = PreviewBudget()
        self._error_poll = None
        self._detect = True
        self._sub_timeout = self.SUBSTREAM_START_TIMEOUT
        self._first_timeout = 8
        self._stall_timeout = self.PREVIEW_TIMEOUT
        self._pending_release: dict[int, int] = {}
        self._low_load = True
        self._hide_motion_grid = True
        self._pending = deque()
        self._last_page_turn = -1.0
        self._retries: dict[int, _PreviewRetry] = {}
        self._manual_stops: set[tuple[str, int]] = set()
        self._preview_active = True
        self._closing = False
        # Executors create their threads on demand. Retain a lane until its last
        # operation finishes, so capture, stop and reuse of each HWND remain FIFO.
        self.set_preview_mode("balanced")
        self._slot_lanes: dict[int, int] = {}
        self._lane_tails: dict[int, Future] = {}
        self._preview_workers = [
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"live-preview-{i}")
            for i in range(max(limit for limit, _ in PREVIEW_LIMITS.values()))
        ]
        self._preview_requests: dict[int, _PreviewStart] = {}
        self._payload.connect(self._first_payload, Qt.ConnectionType.QueuedConnection)
        self._first_frame.connect(self._accept_first_frame, Qt.ConnectionType.QueuedConnection)
        self._preview_finished.connect(self._on_preview_finished, Qt.ConnectionType.QueuedConnection)
        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(1)
        self._preview_timer.timeout.connect(self._start_preview_batch)
        self._health_timer = QTimer(self, interval=1000)
        self._health_timer.timeout.connect(self._check_previews)
        self._zoom_timer = QTimer(self, singleShot=True, interval=120)
        self._zoom_timer.timeout.connect(self._apply_zoom_streams)
        self._zoom_changes = set()
        self._slot_timer = QTimer(self, interval=1)
        self._slot_timer.timeout.connect(self._extend_grid)

        # All-channel paging playlist: list of (device_id, device_name, user_id, channel_no, channel_name)
        self._playlist: list[PreviewItem] = []
        self._current_page = 0

        self.grid_layout = QGridLayout(self)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(4)

        self.slots: list[VideoSlotWidget] = []
        self._prepare_grid()
        self.select_slot(0)
        self._relayout()

    def _prepare_grid(self):
        self._slot_timer.stop()
        self._ensure_slots(16 if self._grid_size > 32 else self._grid_size)
        if len(self.slots) < self._grid_size:
            self._slot_timer.start()

    def _extend_grid(self, through=None):
        # Construct Qt widgets on the GUI thread, yielding between batches.
        # Only a direct selection needs a particular slot synchronously.
        deadline = monotonic() + .005
        limit = min(self._grid_size, len(self.slots) + 4 if through is None else through + 1)
        while len(self.slots) < limit:
            idx = len(self.slots)
            self._ensure_slots(idx + 1)
            slot = self.slots[idx]
            if self.is_zoomed:
                slot.hide()
            else:
                cell = self.geometry_spec.cells[idx]
                slot.set_compact(self.geometry_spec.side >= 4 and cell[3] == 1)
                self.grid_layout.addWidget(slot, *cell)
                slot.show()
            pos = self._current_page * self._grid_size + idx
            if pos < len(self._playlist):
                self._show_waiting(slot, self._playlist[pos])
            if through is None and monotonic() >= deadline:
                break
        if len(self.slots) >= self._grid_size:
            self._slot_timer.stop()
        if self._pending and self._preview_active and not self._preview_timer.isActive():
            self._preview_timer.start(1)

    def _ensure_slots(self, count: int) -> None:
        # Keep previously used HWNDs alive until queued SDK stops have completed.
        for idx in range(len(self.slots), count):
            slot = VideoSlotWidget(idx, self)
            slot.allow_capture = self.level >= Level.EXPORT
            slot.selected.connect(self._select_from_video)
            slot.double_clicked.connect(self._double_click)
            slot.close_requested.connect(self._close_slot)
            slot.capture_requested.connect(self.capture_slot)
            slot.stream_toggle_requested.connect(self.toggle_slot_stream)
            slot.sound_toggle_requested.connect(self.toggle_sound)
            slot.playback_requested.connect(self._on_playback_requested)
            slot.ptz_requested.connect(self._on_ptz_requested)
            slot.surface.zoom3d_selected.connect(
                lambda x1, y1, x2, y2, widget=slot: self._on_zoom3d_selected(widget.slot_index, x1, y1, x2, y2)
            )
            slot.surface.zoom3d_cancelled.connect(
                lambda widget=slot: self._on_zoom3d_cancelled(widget.slot_index)
            )
            self.slots.append(slot)

    def _set_geometry(self, choice):
        self.custom_layout = choice if isinstance(choice, Layout) else None
        self.grid_choice = choice if self.custom_layout or choice in GRID_SIZES else DEFAULT_GRID_SIZE
        self.geometry_spec = self.custom_layout or Layout.standard(self.grid_choice)
        self._grid_size = len(self.geometry_spec.cells)
        self._update_priorities()

    def _update_priorities(self):
        self.priority_slots = self.geometry_spec.priority(self._hd_limit) if self._auto_hd and self.grid_choice != 1 else ()

    @property
    def grid_size(self) -> int:
        return self._grid_size

    @property
    def default_stream(self) -> int:
        return self._default_stream

    def suspend_live_streams(self) -> None:
        self.set_preview_active(False)
        for idx in range(self._grid_size):
            self.stop_slot(idx, "回放暂停预览")
        # Rebuild the queue without starting streams while the grid is hidden.
        self.apply_current_page()

    def set_access(self, level):
        self.level = level
        for slot in self.slots:
            slot.allow_capture = level >= Level.EXPORT
            slot.set_compact(slot._compact)

    def set_preview_active(self, active: bool) -> None:
        if self._preview_active != active:
            for request in self._preview_requests.values():
                if not active:
                    self._budget.release(request)
                elif not request.observed and callable(getattr(self.sdk, "preview_last_data", None)):
                    self._budget.start(request)
        resumed = active and not self._preview_active
        self._preview_active = active
        if resumed:
            self._follow_sound()
        if not active:
            self.stats.finish("暂停预览", monotonic())
            self._stats_timer.stop()
            self._preview_timer.stop()
            self._health_timer.stop()
            self.mute_preview(remember=True)
        else:
            if self._pending and self.stats.key is None:
                start = self._current_page * self._grid_size
                self.stats.begin(self._current_page, self._playlist[start:start+self._grid_size],
                                 self._manual_stops, monotonic())
                self._stats_timer.start(15100)
            self._update_health_timer()
            if self._pending:
                self._preview_timer.start()

    def set_capture_dir(self, capture_dir: Path) -> None:
        self.capture_dir = capture_dir

    def configure_streams(self, config, manager, *, reset=False):
        self.memory.configure(config)
        self._manager = manager
        previous_priority = self.priority_slots
        self._auto_hd, self._hd_limit = config.auto_hd, config.hd_limit
        self._update_priorities()
        self._aspect = config.aspect_mode
        self._highlight_seconds = config.highlight_seconds
        self._locate_priority = config.locate_priority
        manager.read_stream_info = True
        for slot in self.slots:
            self._fit_slot(slot)
        self._detect = config.detect_streams
        self._sub_timeout = min(config.substream_timeout, config.first_frame_timeout)
        self._first_timeout = config.first_frame_timeout
        self._stall_timeout = config.preview_stall_timeout
        self._low_load = config.low_load_preview
        self._hide_motion_grid = config.hide_motion_grid
        if reset or not self._detect:
            self._disabled_substreams.clear()
            self._enabled_substreams.clear()
        if reset:
            self.memory.clear()
            for request in self._preview_requests.values():
                request.main_only = False
            manager.detect_again()
        if reset or previous_priority != self.priority_slots:
            self._sync_streams(range(self._grid_size))
        for idx in self._preview_requests:
            self._update_load(idx)

    def visible_devices(self):
        start = self._current_page * self._grid_size
        page = self._playlist[start:start+self._grid_size]
        if self._zoomed_slot is not None:
            page = page[self._zoomed_slot:self._zoomed_slot+1]
        return {item[0] for item in page if item and item[0]}

    def receiving_channels(self):
        return {(r.item[0], r.item[2], r.item[3]) for r in self._preview_requests.values()
                if r.ready and not r.cancelled.is_set()}

    def _fit_slot(self, slot, target=None):
        if target is None:
            request = self._preview_requests.get(slot.slot_index)
            if request and not request.ready:
                target = (request.item[0], request.item[2], request.item[3], request.stream_type)
            elif (a := slot.assignment):
                target = (a.device_id, a.user_id, a.channel_no, a.stream_type)
        aspect = self._manager.video_aspect(*target) if target and self._manager else None
        slot.surface.fit_video(self._aspect, aspect=aspect)

    def accept_stream_info(self, device, user, flags):
        for slot in self.slots:
            request = self._preview_requests.get(slot.slot_index)
            if ((slot.assignment and slot.assignment.device_id == device)
                    or (request and request.item[0] == device)):
                self._fit_slot(slot)
        if not self._detect or self._closing:
            return
        disabled = {channel for channel, enabled in flags.items() if not enabled}
        # A playing picture outranks stale metadata. A fresh explicit disable
        # outranks cached history, even if the probe finishes after login.
        for request in self._preview_requests.values():
            if request.item[0] == device and request.item[2] == user and request.stream_type == 1 and request.ready:
                disabled.discard(request.item[3])
        self._enabled_substreams[device] = (user, {ch for ch, enabled in flags.items() if enabled})
        self._disabled_substreams[device] = (user, disabled, monotonic() + StreamMemory.MONTH)
        if disabled and self._preview_active:
            for retry in self._retries.values():
                if (retry.item[0] == device and retry.item[2] == user and retry.item[3] in disabled
                        and retry.stream_type == 1 and not retry.stream_fallback):
                    retry.stream_type = 0
                    retry.explicit_failure = True
            self._check_previews()

    def _sub_disabled(self, device, user, channel):
        session, disabled, expiry = self._disabled_substreams.get(device, (None, (), 0))
        return session == user and channel in disabled and monotonic() < expiry

    def _update_overlay(self, idx, request):
        render = getattr(self.sdk, "set_motion_overlay", None)
        if not callable(render):
            return
        hidden = self._hide_motion_grid
        if request.overlay_hidden != hidden:
            request.overlay_hidden = hidden
            request.overlay_attempts = 0
        elif (not request.overlay_future or not request.overlay_future.done()
              or request.overlay_attempts >= 4 or request.overlay_future.result()):
            return

        def apply():
            if request.cancelled.is_set():
                return True
            try:
                result = render(request.handle, not hidden)
            except Exception:
                result = False
            if not result and final and not request.cancelled.is_set() and request.overlay_hidden == hidden:
                self.log_emitted.emit("WARN", f"[{request.item[1]} · {request.item[4]}] 本机移动侦测叠加设置未生效")
            return result

        final = request.overlay_attempts == 3
        request.overlay_attempts += 1
        request.overlay_future = self._submit_slot(idx, apply)

    def _update_load(self, idx):
        request = self._preview_requests.get(idx)
        if request and self.slots[idx].assignment:
            self._update_overlay(idx, request)
        setter = getattr(self.sdk, "set_preview_load", None)
        if not request or request.stream_type != 0 or not self.slots[idx].assignment or not callable(setter):
            return
        reduced = self._low_load and self._grid_size > 1 and self._zoomed_slot != idx
        if idx in self.priority_slots:
            reduced = False
        if reduced != request.reduced:
            request.reduced = reduced
            request.load_attempts = 0
        elif (not request.load_future or not request.load_future.done()
              or request.load_attempts >= 4 or request.load_future.result() is not None):
            return

        def apply():
            if request.cancelled.is_set():
                return False
            try:
                result = setter(request.handle, reduced)
                if not result and not reduced:
                    if request.load_attempts >= 4:
                        self.log_emitted.emit("WARN", "播放库未恢复完整解码，请重新打开画面")
                    return None
                return result
            except Exception as exc:
                self.log_emitted.emit("WARN", f"调整主码流解码负载失败：{exc}")
                return False

        request.load_attempts += 1
        request.load_future = self._submit_slot(idx, apply)

    def _stream_for(self, idx: int, item=None, *, trace=False) -> int:
        if idx == self._zoomed_slot or (self._default_stream == AUTO_STREAM and idx in self.priority_slots):
            return 0
        target = self._default_stream
        if target == AUTO_STREAM:
            target = int(self._grid_size >= self._auto_grid)
        if target == 1 and self._detect and item:
            device, _, user, channel, _ = item
            session, enabled = self._enabled_substreams.get(device, (None, ()))
            known_sub = session == user and channel in enabled
            disabled = self._sub_disabled(device, user, channel)
            main = disabled or self.memory.main_preferred(device, channel, infer=not known_sub)
            if trace:
                direct = self.memory.preferred(device, channel)
                if disabled:
                    reason = "设备配置禁用子码流"
                elif direct is not None:
                    reason = "通道记忆命中"
                elif main:
                    reason = "整机记忆命中"
                elif not self.memory.enabled:
                    reason = "记忆关闭"
                else:
                    reason = "未命中，尝试子码流"
                self.log_emitted.emit("INFO", f"[{item[1]} · 通道{channel}] 码流选择 · {reason} · "
                                      + ("主码流" if main else "子码流"))
            if main:
                return 0
        return target

    @property
    def is_zoomed(self) -> bool:
        return self._zoomed_slot is not None

    def set_default_stream(self, stream_type: int, auto_grid: int | None = None) -> None:
        threshold = self._auto_grid if auto_grid is None else auto_grid
        changed = (self._grid_size >= threshold) != (self._grid_size >= self._auto_grid)
        self._auto_grid = threshold
        if self._default_stream != stream_type or (stream_type == AUTO_STREAM and changed):
            self._default_stream = stream_type
            self._sync_streams(range(self._grid_size))

    def _sync_streams(self, indices) -> None:
        for idx in indices:
            retry = self._retries.get(idx)
            if retry is not None:
                retry.stream_type = self._stream_for(idx, retry.item)
                retry.stream_fallback = False
            request = self._preview_requests.get(idx)
            if request is None:
                continue
            target = self._stream_for(idx, request.item)
            if request.stream_type == target or (self._detect and request.main_only):
                self._update_load(idx)
                continue
            a = self.slots[idx].assignment
            item = (a.device_id, a.device_name, a.user_id, a.channel_no, a.channel_name) if a else request.item
            self.stop_slot(idx)
            self._pending.append((idx, item))
        if self._pending and self._preview_active:
            self._preview_timer.start()

    @property
    def selected_slot(self):
        return self._selected_slot

    def clear_location(self):
        self._highlight.stop()
        if self.slots[self._selected_slot].located:
            self.slots[self._selected_slot].set_located(False)

    def _select_from_video(self, idx):
        self.select_slot(idx)
        a = self.slots[idx].assignment
        pos = self._current_page * self._grid_size + idx
        if a:
            self.channel_clicked.emit(a.device_id, a.channel_no)
        elif pos < len(self._playlist):
            dev, _, _, number, _ = self._playlist[pos]
            if dev and number >= 0:
                self.channel_clicked.emit(dev, number)

    def select_slot(self, idx: int) -> None:
        if idx >= len(self.slots):
            self._extend_grid(idx)
        self.clear_location()
        if idx == self._selected_slot and self.slots[idx]._is_selected:
            return
        if self._zoom3d_slot is not None and idx != self._zoom3d_slot:
            self.cancel_3d_zoom()
        self.slots[self._selected_slot].set_selected(False)
        self._selected_slot = idx
        self.slots[idx].set_selected(True)
        self._follow_sound()
        self.sound_state_changed.emit()

    @property
    def zoom3d_active(self) -> bool:
        return self._zoom3d_slot is not None

    def selected_assignment(self) -> SlotAssignment | None:
        return self.slots[self._selected_slot].assignment

    def begin_3d_zoom(self) -> bool:
        if self._closing or self.selected_assignment() is None:
            return False
        self.cancel_3d_zoom()
        idx = self._selected_slot
        self._zoom3d_slot = idx
        self.slots[idx].surface.set_zoom3d_mode(True)
        self.zoom3d_state_changed.emit(True)
        return True

    def cancel_3d_zoom(self) -> None:
        if self._zoom3d_slot is None:
            return
        idx, self._zoom3d_slot = self._zoom3d_slot, None
        self.slots[idx].surface.set_zoom3d_mode(False)
        self.zoom3d_state_changed.emit(False)

    def _on_zoom3d_cancelled(self, idx: int) -> None:
        if self._zoom3d_slot == idx:
            self._zoom3d_slot = None
            self.zoom3d_state_changed.emit(False)

    def _on_zoom3d_selected(self, idx: int, x1: int, y1: int, x2: int, y2: int) -> None:
        self._zoom3d_slot = None
        self.zoom3d_state_changed.emit(False)
        assignment = self.slots[idx].assignment
        if assignment is None:
            return
        self.zoom3d_requested.emit(
            assignment.device_id, assignment.user_id, assignment.channel_no,
            x1, y1, x2, y2,
        )

    def selected_sound_state(self) -> tuple[bool, bool]:
        selected = self.slots[self._selected_slot].assignment
        return selected is not None, bool(selected and selected.device_id in self._sound_devices)

    def _follow_sound(self):
        idx = self._selected_slot
        current = self._sound_request[0] if self._sound_request else self._sound_slot
        if current == idx or not self._preview_active or self._closing:
            return
        if current is not None:
            self.mute_preview(remember=True)
        assignment = self.slots[idx].assignment
        if assignment and assignment.device_id in self._sound_devices:
            self._sound_request = (idx, assignment.real_handle, 0)
            self._try_open_sound()

    def toggle_selected_sound(self) -> None:
        self.toggle_sound(self._selected_slot)

    def toggle_sound(self, idx: int) -> None:
        slot = self.slots[idx]
        if slot.assignment is None:
            return
        device = slot.assignment.device_id
        if idx == self._selected_slot and device in self._sound_devices:
            self.mute_preview()
        else:
            self._sound_devices.add(device)
            if idx != self._selected_slot:
                self.select_slot(idx)
            else:
                self._follow_sound()
        self.sound_state_changed.emit()

    def sound_is_pending(self) -> bool:
        return self._sound_request is not None and self._sound_request[0] == self._selected_slot

    def _cancel_sound_request(self) -> None:
        self._sound_retry.stop()
        if self._sound_request is not None:
            self._sound_request = None
            self.sound_state_changed.emit()

    def _try_open_sound(self) -> None:
        request = self._sound_request
        if request is None:
            return
        idx, handle, attempt = request
        slot = self.slots[idx]
        if slot.assignment is None or slot.assignment.real_handle != handle:
            self._cancel_sound_request()
            return
        stream = self._preview_requests[idx]
        stream.audio_future = self._audio_worker.submit(self._set_audio, stream, request)

    def _set_audio(self, stream: _PreviewStart, request: tuple | None) -> None:
        try:
            if request is None:
                if self._audio_stream is not stream:
                    return
                self.sdk.set_preview_sound(stream.handle, False)
                self._audio_stream = None
            elif not stream.cancelled.is_set():
                if self._audio_stream is not None:
                    raise RuntimeError("请先关闭上一路预览声音")
                # Only explicit sound requests may query audio capabilities.
                query = getattr(self.sdk, "preview_audio_config", None)
                if stream.audio_flags is None and callable(query):
                    try:
                        stream.audio_flags = query(stream.item[2], stream.item[3])
                    except Exception:
                        stream.audio_flags = (None, None)
                if stream.cancelled.is_set():
                    return
                if stream.audio_flags and stream.audio_flags[stream.stream_type] is False:
                    raise RuntimeError("当前码流配置为仅视频，无法开启声音。视频预览不受影响。")
                self.sdk.set_preview_sound(stream.handle, True)
                self._audio_stream = stream
        except Exception as exc:
            if stream.cancelled.is_set() and self._audio_stream is stream:
                self._audio_stream = None
                self.log_emitted.emit("WARN", f"关闭预览声音失败：{exc}")
            self._audio_finished.emit(stream, request, exc)
        else:
            if request is not None:
                self._audio_finished.emit(stream, request, None)

    def _on_audio_finished(self, stream: _PreviewStart, request: tuple | None, exc) -> None:
        if self._closing or stream.cancelled.is_set():
            return
        if request is None:
            # A failed mute leaves the old channel audible and available for a retry.
            self._cancel_sound_request()
            self._sound_slot = next(i for i, active in self._preview_requests.items() if active is stream)
            self.slots[self._sound_slot].set_sound_active(True)
            self.select_slot(self._sound_slot)
            self._report_sound_error(str(exc))
            return
        if request is not self._sound_request:
            return
        idx, handle, attempt = request
        slot = self.slots[idx]
        if exc is not None:
            if isinstance(exc, HikSDKError) and exc.error_code == NET_PLAYM4_ORDER_ERROR:
                if attempt < 6:
                    self._sound_request = (idx, handle, attempt + 1)
                    self.select_slot(idx)
                    self._sound_retry.start(400)
                    return
                self._cancel_sound_request()
                self._check_sound_config(idx, slot.assignment)
                return
            self._cancel_sound_request()
            if stream.audio_flags and stream.audio_flags[stream.stream_type] is False:
                self.log_emitted.emit("INFO", "当前码流仅含视频，跳过本路声音")
                return
            self._report_sound_error(str(exc))
            return
        self._cancel_sound_request()
        self._sound_slot = idx
        slot.set_sound_active(True)
        self.sound_state_changed.emit()

    def _check_sound_config(self, idx: int, assignment: SlotAssignment) -> None:
        def inspect() -> None:
            try:
                flags = self.sdk.preview_audio_config(assignment.user_id, assignment.channel_no)
            except Exception:
                flags = (None, None)
            try:
                self._sound_config_checked.emit(idx, assignment.real_handle, flags)
            except RuntimeError:
                pass

        self._submit_slot(idx, inspect)

    def _on_sound_config_checked(self, idx: int, handle: int, flags: tuple) -> None:
        assignment = self.slots[idx].assignment
        if assignment is None or assignment.real_handle != handle or self._sound_slot == idx:
            return
        if self._sound_request is not None and self._sound_request[0] == idx:
            return
        stream = assignment.stream_type
        name, other = ("主码流", "子码流") if stream == 0 else ("子码流", "主码流")
        if flags[stream] is False:
            hint = f"{name}在设备上配置为仅视频。"
            if flags[1 - stream] is True:
                hint += f"{other}配置了音频，可切换后开启声音。"
            elif flags[1 - stream] is False:
                hint += f"{other}也配置为仅视频。"
            else:
                hint += "可在设备的编码设置中检查「视频和音频」。"
        elif flags[stream] is True:
            hint = f"{name}已配置音频，但播放器仍拒绝开声（502）。请确认该通道已有有效拾音。"
        else:
            hint = f"播放库未能开启{name}声音（502），无法读取设备的音频配置。"
        self._report_sound_error(f"{assignment.channel_name}：{hint}")

    def mute_preview(self, *, remember=False) -> bool:
        if not remember:
            assignment = self.selected_assignment()
            if assignment:
                self._sound_devices.discard(assignment.device_id)
        idx = self._sound_request[0] if self._sound_request else self._sound_slot
        self._cancel_sound_request()
        self._clear_sound_slot()
        if idx is not None:
            stream = self._preview_requests[idx]
            stream.audio_future = self._audio_worker.submit(self._set_audio, stream, None)
        if not remember:
            self.sound_state_changed.emit()
        return True

    def _clear_sound_slot(self) -> None:
        if self._sound_slot is not None:
            self.slots[self._sound_slot].set_sound_active(False)
            self._sound_slot = None
            self.sound_state_changed.emit()

    def _report_sound_error(self, message: str) -> None:
        self.log_emitted.emit("WARN", message)
        self.sound_error.emit(message)

    def set_grid_size(self, size: int | Layout) -> None:
        self.cancel_3d_zoom()
        previous_zoom = self._zoomed_slot
        self.clear_location()
        previous_size, previous_choice = self._grid_size, self.grid_choice
        self._set_geometry(size)
        size = self._grid_size
        refresh_streams = self.grid_choice != previous_choice
        self._zoomed_slot = None
        self._manual_stops.clear()
        # Stop streams in slots that become hidden
        for i in range(size, previous_size):
            self.stop_slot(i)
        self._prepare_grid()
        if self._selected_slot >= size:
            self.select_slot(0)
        self._relayout()
        if self._playlist:
            self._current_page = 0
            self.apply_current_page()
        else:
            self._emit_page_status()
        for idx in self._preview_requests:
            self._update_load(idx)
        if refresh_streams:
            self._sync_streams(range(size))
        elif previous_zoom is not None and previous_zoom < size:
            self._sync_streams((previous_zoom,))

    def exit_zoom(self) -> bool:
        if self._zoomed_slot is None:
            return False
        self.cancel_3d_zoom()
        previous = self._zoomed_slot
        self._zoomed_slot = None
        self._relayout()
        self._queue_zoom_streams((previous,))
        return True

    def _queue_zoom_streams(self, indices):
        for idx in indices:
            request = self._preview_requests.get(idx)
            if request and (request.main_only or request.stream_type == self._stream_for(idx, request.item)):
                self._update_load(idx)
            self._zoom_changes.add(idx)
        if not self._closing:
            self._zoom_timer.start()

    def _apply_zoom_streams(self):
        changes, self._zoom_changes = self._zoom_changes, set()
        self._sync_streams(i for i in changes if i < self._grid_size)

    def _double_click(self, idx):
        if not self.slots[idx].assignment and idx not in self._preview_requests:
            self.view_action.emit(idx, "pick", None)
        else:
            self.toggle_zoom(idx)

    def toggle_zoom(self, idx: int) -> None:
        if self._grid_size == 1:
            return
        self.cancel_3d_zoom()
        previous = self._zoomed_slot
        if previous == idx:
            self.exit_zoom()
            return
        audible = self._sound_request[0] if self._sound_request else self._sound_slot
        if audible not in (None, idx):
            self.mute_preview(remember=True)
        self._zoomed_slot = idx
        self.select_slot(idx)
        self._relayout()
        self._queue_zoom_streams((idx,) if previous is None else (previous, idx))

    def _relayout(self) -> None:
        while self.grid_layout.count():
            self.grid_layout.takeAt(0)

        indices = (self._zoomed_slot,) if self.is_zoomed else range(min(self._grid_size, len(self.slots)))
        visible = set(indices)
        cells = grid_cells(1) if self.is_zoomed or self._grid_size == 1 else self.geometry_spec.cells
        side = max(row + span for row, _, span, _ in cells)
        for i in range(8):
            self.grid_layout.setRowStretch(i, int(i < side))
            self.grid_layout.setColumnStretch(i, int(i < side))
        for idx, slot in enumerate(self.slots):
            slot.setVisible(idx in visible)
        for pos, idx in enumerate(indices):
            slot = self.slots[idx]
            slot.set_compact(not self.is_zoomed and self.geometry_spec.side >= 4 and cells[pos][3] == 1)
            self.grid_layout.addWidget(slot, *cells[pos])

    def set_preview_mode(self, mode: str) -> None:
        self._start_limit, self._device_limit = PREVIEW_LIMITS[mode]
        self._device_ceiling = self._device_limit if mode == "compatible" else self._start_limit

    def _submit_slot(self, idx: int, action, *args) -> Future:
        # Called only by the GUI thread. A busy lane may also contain an earlier
        # stop for this slot, so never cancel a tail future out of order.
        lane = self._slot_lanes.get(idx)
        if lane is None or self._lane_tails[lane].done():
            lane = next((i for i in range(len(self._preview_workers))
                         if i not in self._lane_tails or self._lane_tails[i].done()),
                        idx % len(self._preview_workers))
            self._slot_lanes[idx] = lane
        future = self._preview_workers[lane].submit(action, *args)
        self._lane_tails[lane] = future
        return future

    def _starting_counts(self):
        return self._budget.counts(monotonic())

    def _available_starts(self):
        return max(0, self._start_limit - len(self._budget.opening))

    def _limit(self, device):
        return self._budget.limit(device, self._device_limit, self._device_ceiling)

    def _bandwidth_failure(self, idx, request):
        item = request.item
        device = item[0]
        now = monotonic()
        # One cheaper pull is allowed only for a fresh main stream, never after
        # an unavailable substream or when another tile has already hit the cap.
        cheaper = (self._detect and request.stream_type == 0 and not request.stream_fallback
                   and not request.retry_attempt and not self._sub_disabled(device, item[2], item[3])
                   and not self.memory.main_preferred(device, item[3])
                   and self._budget.cooldown.get(device, 0) <= now)
        if cheaper and device not in self._budget.slow:
            self._budget.slow[device] = now + 90
            self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] 设备带宽不足，尝试子码流")
            self.play_in_slot(idx, *item, stream_type=1, stream_fallback=True)
            return
        self.stats.issue(idx, "带宽不足")
        due = self._budget.overflow(device, now)
        self._retries[idx] = _PreviewRetry(item, request.stream_type, request.retry_attempt + 1,
                                          due, request.stalls, request.stream_fallback,
                                          request.software_only, request.explicit_failure)
        self.slots[idx].set_idle("设备带宽不足，等待重试…")
        self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] 设备带宽不足，暂停新增取流 {due-now:.0f} 秒")
        self._update_health_timer()

    def play_in_slot(
        self,
        slot_idx: int,
        device_id: str,
        device_name: str,
        user_id: int,
        channel_no: int,
        channel_name: str,
        stream_type: int | None = None,
        *,
        retry_attempt: int = 0,
        stalls: int = 0,
        stream_fallback: bool = False,
        explicit_failure: bool = False,
        software_only: bool = False,
    ) -> bool:
        if self._closing or not (0 <= slot_idx < self._grid_size):
            return False
        if self.channel_guard and not self.channel_guard(device_id, user_id, channel_no):
            return False
        if slot_idx >= len(self.slots):
            self._extend_grid(slot_idx)
        if slot_idx in self._preview_requests or slot_idx in self._retries:
            self.stop_slot(slot_idx)
        item = (device_id, device_name, user_id, channel_no, channel_name)
        stype = self._stream_for(slot_idx, item, trace=True) if stream_type is None else stream_type
        active = self._starting_counts()
        if self._available_starts() <= 0 or active[device_id] >= self._limit(device_id):
            self._retries[slot_idx] = _PreviewRetry(
                item, stype, retry_attempt, max(monotonic(), self._budget.cooldown.get(device_id, 0)),
                stalls, stream_fallback, software_only, explicit_failure)
            self.slots[slot_idx].set_idle("等待取流…")
            self._update_health_timer()
            return True
        slot = self.slots[slot_idx]
        slot.title_label.setText(f"{channel_name} · 连接中")
        self._fit_slot(slot, (device_id, user_id, channel_no, stype))
        slot.stage_stack.setCurrentWidget(slot.surface)
        request = _PreviewStart(item, stype, retry_attempt, slot.surface.decoder_hwnd())
        request.software_only = software_only
        request.stream_fallback = stream_fallback
        disabled = self._detect and self._sub_disabled(device_id, user_id, channel_no)
        request.main_only = stype == 0 and (stream_fallback or (
            disabled and self._stream_for(slot_idx) == 1 and stream_type is None))
        request.explicit_failure = explicit_failure or disabled
        request.stalls = stalls
        self._preview_requests[slot_idx] = request
        self._budget.start(request)
        request.future = self._submit_slot(slot_idx, self._start_preview, slot_idx, request)
        return True

    def _start_preview(self, slot_idx: int, request: _PreviewStart) -> None:
        if request.cancelled.is_set():
            return
        _, _, user_id, channel_no, _ = request.item
        error = None
        try:
            # All operations for a slot are serialized by _submit_slot.
            old = self._pending_release.get(slot_idx)
            if old is not None:
                self.sdk.stop_realplay(old)
                self._pending_release.pop(slot_idx, None)
                if request.cancelled.is_set():
                    return
            options = {"software_only": True} if request.software_only and hasattr(self.sdk, "configure_video") else {}
            if self.channel_guard and not self.channel_guard(request.item[0], user_id, channel_no):
                raise PermissionError("通道未授权或登录已失效")
            request.pull_started = monotonic()
            request.handle = self.sdk.start_realplay(user_id, channel_no, request.hwnd,
                                                     stream_type=request.stream_type, **options)
            request.opened = monotonic()
        except Exception as exc:
            error = exc
        if not request.cancelled.is_set():
            self._preview_finished.emit(slot_idx, request, error)

    def _first_payload(self, idx, request):
        if (self._closing or not self._preview_active or self._preview_requests.get(idx) is not request
                or request.observed or request.cancelled.is_set()):
            return
        stamp = self.sdk.preview_last_data(request.handle)
        if not stamp or stamp <= request.pull_started:
            return
        self._budget.release(request)
        request.observed = True
        self._record_payload(request, stamp)
        if request.has_counter:
            self._probe_frames(idx, request, monotonic())
        self._confirm_stream(request, self.slots[idx].assignment)
        self._update_stats()
        if self._pending:
            self._preview_timer.start(1)

    def _record_payload(self, request, stamp):
        device, name, _, _, label = request.item
        wait = max(0, stamp - request.opened)
        if wait >= self._sub_timeout:
            self._budget.slow[device] = monotonic() + 90
            self._budget.quick.pop(device, None)
        self.log_emitted.emit("INFO", f"[{name} · {label}] 首次收包确认 {(stamp-request.pull_started)*1000:.0f} ms"
                              f"，SDK {(request.opened-request.pull_started)*1000:.0f} ms，句柄后等待 {wait*1000:.0f} ms")

    def _on_preview_finished(self, slot_idx: int, request: _PreviewStart, error: Exception | None) -> None:
        if self._closing or self._preview_requests.get(slot_idx) is not request:
            return
        device_id, device_name, user_id, channel_no, channel_name = request.item
        if self.channel_guard and not self.channel_guard(device_id, user_id, channel_no):
            self.stop_slot(slot_idx)
            return
        slot = self.slots[slot_idx]
        if error is not None:
            self._budget.quick.pop(device_id, None)
            self.stats.issue(slot_idx, "启动失败")
            self._preview_requests.pop(slot_idx)
            self._budget.release(request)
            if (slot_idx not in self._pending_release and isinstance(error, HikSDKError)
                    and error.error_code in (800, BANDWIDTH)):
                self._bandwidth_failure(slot_idx, request)
                return
            retryable = slot_idx in self._pending_release or getattr(error, "retryable", True)
            if (slot_idx not in self._pending_release and self._detect and request.stream_type == 1
                    and isinstance(error, HikSDKError) and error.error_code == NO_SUB):
                self.memory.observe(device_id, channel_no, sub=False, missing=True)
            code_fallback = getattr(error, "error_code", None) in self.STREAM_FALLBACK_CODES
            if (slot_idx not in self._pending_release and self._detect and retryable
                    and not request.stream_fallback and (request.stream_type == 1 or code_fallback)):
                # Some recorders reject the configured stream (bandwidth, missing
                # sub stream or firmware limits). Try the other stream once before
                # falling back to the normal retry schedule.
                fallback = 1 if request.stream_type == 0 else 0
                names = ("主码流", "子码流")
                current = names[request.stream_type] if request.stream_type in (0, 1) else names[0]
                self.log_emitted.emit(
                    "WARN", f"[{channel_name}] {current}启动失败，改用{names[fallback]}重试：{error}",
                )
                self.play_in_slot(
                    slot_idx, *request.item, stream_type=fallback,
                    retry_attempt=request.retry_attempt, stalls=request.stalls, stream_fallback=True,
                    software_only=request.software_only,
                    explicit_failure=isinstance(error, HikSDKError) and error.error_code in (23, NO_SUB),
                )
                slot.title_label.setToolTip(f"{device_name} · {channel_name}\n{error}")
                return
            if retryable:
                self._schedule_preview_retry(
                    slot_idx, request.item, request.stream_type,
                    request.retry_attempt, request.stalls, software_only=request.software_only,
                    startup=slot_idx not in self._pending_release and getattr(error, "error_code", 0) not in (7, 8, 9, 10),
                    fallback=request.stream_fallback, explicit=request.explicit_failure,
                )
            else:
                slot.set_idle("预览失败")
                slot.title_label.setText(channel_name)
            slot.title_label.setToolTip(f"{device_name} · {channel_name}\n{error}")
            self.log_emitted.emit("ERROR", f"[{device_name} - {channel_name}] {error}")
            return

        supports = getattr(self.sdk, "supports_preview_frames", None)
        request.has_counter = (supports(request.handle) if callable(supports)
                               else callable(getattr(self.sdk, "preview_frames", None)))
        elapsed = monotonic() - request.started
        if elapsed >= 2 or slot_idx == self._selected_slot:
            self.log_emitted.emit("INFO", f"[{device_name} · {channel_name}] 预览句柄就绪 {elapsed * 1000:.0f} ms")
        slot.set_playing(
            SlotAssignment(
                device_id=device_id,
                device_name=device_name,
                user_id=user_id,
                channel_no=channel_no,
                channel_name=channel_name,
                stream_type=request.stream_type,
                real_handle=request.handle,
            )
        )
        actual = "主码流" if request.stream_type == 0 else "子码流"
        if request.stream_fallback:
            reason = "起播异常自动回退"
        elif slot_idx == self._zoomed_slot:
            reason = "单画面放大"
        elif self._default_stream == AUTO_STREAM and slot_idx in self.priority_slots:
            reason = "重点窗口自动高清"
        elif request.stream_type != self._stream_for(slot_idx):
            reason = "设备能力或通道记忆"
        elif self._default_stream == AUTO_STREAM:
            reason = "按分屏自动选择"
        else:
            reason = "当前预览设置"
        policy = ("主码流", "子码流", "自动码流")[self._default_stream]
        slot.title_label.setToolTip(f"{device_name} · {channel_name}\n策略 {policy} · 实际 {actual} · {reason}")
        if slot_idx == self._selected_slot:
            self._follow_sound()
            self.sound_state_changed.emit()
        self._fit_slot(slot)
        self._update_load(slot_idx)
        last_data = getattr(self.sdk, "preview_last_data", None)
        if not callable(last_data) or last_data(request.handle) is None:
            # No packet callback will free this slot. Start frame monitoring
            # now and refill the queue without waiting for the health timer.
            self._budget.release(request)
            if callable(last_data) and request.has_counter:
                request.fallback_counter = True
                self._probe_frames(slot_idx, request, monotonic())
            if self._preview_active and self._pending:
                self._preview_timer.start(1)
        elif callable(register := getattr(self.sdk, "on_first_data", None)):
            def notify():
                if not request.cancelled.is_set():
                    try:
                        self._payload.emit(slot_idx, request)
                    except RuntimeError:
                        pass  # The Qt widget was destroyed during callback delivery.
            register(request.handle, notify)
        if self._health_timer.interval() != 250:
            self._health_timer.setInterval(250)
        self._update_health_timer()

    def _schedule_preview_retry(self, slot_idx: int, item: PreviewItem, stream_type: int, attempt: int, stalls: int = 0,
                                *, software_only=False, startup=False, fallback=False, explicit=False) -> None:
        delays = (0.5, 1, 2, 5, 12, 24, 48, 60) if startup else self.RETRY_DELAYS
        delay = delays[min(attempt, len(delays) - 1)]
        self._retries[slot_idx] = _PreviewRetry(item, stream_type, attempt + 1, monotonic() + delay,
                                                stalls, fallback, software_only, explicit)
        slot = self.slots[slot_idx]
        slot.set_idle("等待释放旧预览…" if slot_idx in self._pending_release else "预览恢复中…")
        slot.title_label.setText(item[4])
        slot.title_label.setToolTip(f"{item[1]} · {item[4]}")
        if delay < 1:
            self._health_timer.setInterval(250)
        self._update_health_timer()

    def _update_health_timer(self) -> None:
        needs_check = self._retries or any(slot.assignment is not None for slot in self.slots)
        if self._preview_active and needs_check:
            if not self._health_timer.isActive():
                self._health_timer.start()
        else:
            self._health_timer.stop()

    def _probe_frames(self, idx, request, now):
        probe = getattr(self.sdk, "preview_frames", None)
        if not request.has_counter or not callable(probe):
            return
        future = request.frame_future
        if future is not None:
            if not future.done():
                return
            request.frame_future = None
            try:
                frames = future.result()
            except Exception:
                frames = None
            if type(frames) is not int or frames < 0:
                # A port may not have been allocated yet. Unknown is not a
                # decoded frame, nor proof that a previously healthy picture froze.
                request.frames = None
                if request.fallback_counter:
                    request.frame_at = 0.0
                return
            # Some live ports expose only a constant or unsupported counter.
            # Require two different samples before using it for recovery.
            if (frames and frames != request.frames
                    and (not request.fallback_counter or request.frames is not None)):
                if not request.frame_at:
                    elapsed = (now - request.started) * 1000
                    self.log_emitted.emit("INFO", f"[{request.item[1]} · {request.item[4]}] 检测到首帧 {elapsed:.0f} ms")
                request.frame_at = now
            request.frames = frames
        if now >= request.next_probe:
            request.next_probe = now + (2 if request.frame_at or request.fallback_counter else 0.25)
            request.frame_future = self._submit_slot(idx, probe, request.handle)
            if not request.frame_at:
                def notify(done):
                    if request.cancelled.is_set() or done.cancelled() or done.exception():
                        return
                    frames = done.result()
                    if type(frames) is int and frames > 0:
                        self._first_frame.emit(idx, request)
                request.frame_future.add_done_callback(notify)

    def _accept_first_frame(self, idx, request):
        if (self._closing or not self._preview_active or request.cancelled.is_set()
                or self._preview_requests.get(idx) is not request or request.frame_at):
            return
        self._probe_frames(idx, request, monotonic())
        self._confirm_stream(request, self.slots[idx].assignment)
        self._update_stats()

    def _confirm_stream(self, request, assignment):
        if request.ready:
            return
        if not (request.frame_at or (request.observed and not request.has_counter)):
            return
        request.ready = True
        now = monotonic()
        self._budget.observe(assignment.device_id, now - request.opened, now)
        self.reception_changed.emit()
        if not self._detect:
            return
        device, channel = assignment.device_id, assignment.channel_no
        sub = request.stream_type == 1
        if sub:
            info = self._disabled_substreams.get(device)
            if info and info[0] == assignment.user_id:
                info[1].discard(channel)
        # Manual main, zoom and reopens from cache do not count as sub failures.
        if sub or request.main_only:
            previous = self.memory.preferred(device, channel)
            self.memory.observe(device, channel, sub=sub, explicit=request.explicit_failure)
            if self.memory.enabled and previous != int(sub):
                choice = "子码流" if sub else "主码流"
                self.log_emitted.emit("INFO", f"[{assignment.device_name} · 通道{channel}] 码流记忆更新 · {choice}")

    def _check_previews(self) -> None:
        if not self._preview_active or self._closing:
            return
        now = monotonic()
        starting = False
        last_data = getattr(self.sdk, "preview_last_data", None)
        if last_data is not None:
            query = getattr(self.sdk, "preview_error", None)
            poll = getattr(self.sdk, "poll_preview_errors", None)
            if (callable(poll) and (self._error_poll is None or self._error_poll.done())
                    and any(not r.observed and r.opened for r in self._preview_requests.values())):
                self._error_poll = self._preview_workers[0].submit(poll)
            silent = Counter(r.item[0] for r in self._preview_requests.values()
                             if r.stream_type == 1 and not r.observed and r.opened
                             and now - r.opened >= self._sub_timeout
                             and last_data(r.handle) == 0)
            for idx, slot in enumerate(self.slots[:self._grid_size]):
                assignment = slot.assignment
                if assignment is None:
                    continue
                self._update_load(idx)
                activity = last_data(assignment.real_handle)
                request = self._preview_requests.get(idx)
                if not request:
                    continue
                if activity is None:
                    self.stats.issue(idx, "无收包统计")
                    self._budget.release(request)
                    if not request.has_counter:
                        continue
                    request.fallback_counter = True
                    self._probe_frames(idx, request, now)
                    if not request.frame_at or request.frames is None:
                        if not request.monitor_warning and now - request.opened >= self._first_timeout:
                            request.monitor_warning = True
                            self.log_emitted.emit("WARN", f"[{assignment.channel_name}] 无可靠帧计数，断流监测不可用")
                        continue
                    if not request.observed:
                        self.log_emitted.emit("INFO", f"[{assignment.channel_name}] 已启用播放器帧计数监测")
                        request.observed = True
                    activity = request.frame_at
                else:
                    self._probe_frames(idx, request, now)
                if not request.observed and (activity > request.pull_started or request.frame_at):
                    request.observed = True
                    self._budget.release(request)
                    if activity and activity > request.pull_started:
                        self._record_payload(request, activity)
                    if self._pending:
                        self._preview_timer.start(1)
                self._confirm_stream(request, assignment)
                try_main = self._detect and assignment.stream_type == 1 and not request.stream_fallback
                waiting = try_main and not request.observed
                failure = query(request.handle) if not request.observed and callable(query) else 0
                if failure in (800, BANDWIDTH):
                    self.stop_slot(idx, "设备带宽不足")
                    self._bandwidth_failure(idx, request)
                    continue
                last = max(activity, request.opened, request.frame_at)
                timeout = self._stall_timeout if request.observed else self._first_timeout
                if waiting:
                    disabled = self._sub_disabled(assignment.device_id, assignment.user_id, assignment.channel_no)
                    device = assignment.device_id
                    if disabled or failure in (NO_SUB, 57):
                        timeout = 0
                    else:
                        if silent[device] >= 2:
                            self._budget.slow[device] = now + 90
                        timeout = self._sub_timeout
                        if self._budget.slow.get(device, 0) > now:
                            timeout = max(timeout, min(3.0, timeout * 2, self._first_timeout))
                if not request.ready and now - request.opened < (timeout if waiting else self._first_timeout):
                    starting = True
                reconnect = getattr(self.sdk, "preview_recovering", None)
                since = reconnect(assignment.real_handle) if callable(reconnect) else 0
                # Reconnect grace belongs only to an established stream. SDK
                # reconnect events during acquisition must not mask first-data deadlines.
                if (request.ready and since and 0 <= now - since < self.SDK_GRACE
                        and now - last < timeout + self.SDK_GRACE):
                    if not request.recovery_seen:
                        self.log_emitted.emit("WARN", f"[{assignment.channel_name}] 等待 SDK 自动重连")
                        request.recovery_seen = True
                    continue
                request.recovery_seen = False
                # One software retry, then the other stream. A main player
                # without reliable frame telemetry must not loop forever.
                no_frame = (request.observed and not request.ready
                            and (not request.software_only or try_main or request.frames == 0)
                            and now - request.opened >= self._first_timeout)
                frozen = (request.frames is not None and request.frame_at
                          and now - request.frame_at >= self._stall_timeout)
                stalled = now - last >= timeout or failure == LINK_FAILED
                if stalled or no_frame or frozen:
                    attempt = request.stalls if last - request.opened < self._stall_timeout or frozen else 0
                    decode = not stalled and (no_frame or frozen)
                    reason = ("解码停滞" if frozen else "首帧超时") if decode else (
                        "数据中断" if request.observed else "起播无数据")
                    if failure == LINK_FAILED:
                        reason = "SDK 取流连接失败"
                    self._budget.quick.pop(assignment.device_id, None)
                    self.stats.issue(idx, reason)
                    self.stop_slot(idx, reason)
                    item = (assignment.device_id, assignment.device_name, assignment.user_id,
                            assignment.channel_no, assignment.channel_name)
                    if decode and not request.software_only:
                        self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] {reason}，重试软件解码")
                        self._retries[idx] = _PreviewRetry(
                            item, assignment.stream_type, attempt, now, attempt + 1,
                            stream_fallback=request.stream_fallback, software_only=True,
                            explicit_failure=request.explicit_failure)
                        continue
                    # A key can be accepted before any encrypted data arrives. Zero
                    # frames alone cannot distinguish a wrong key from a bad codec.
                    keyed = getattr(self.sdk, "uses_stream_key", None)
                    if (no_frame and request.software_only and request.frames == 0
                            and callable(keyed) and keyed(assignment.user_id) is True):
                        hint = "已收流但未解码，请核对码流密钥或编码"
                        self.slots[idx].set_idle(hint)
                        self.slots[idx].title_label.setText(item[4])
                        self.slots[idx].title_label.setToolTip(hint)
                        self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] {hint}，已暂停自动重试")
                        self._retries[idx] = _PreviewRetry(item, assignment.stream_type, 0, float("inf"))
                        continue
                    if (decode and request.software_only and assignment.stream_type == 0
                            and self._detect and not request.stream_fallback
                            and not self._sub_disabled(item[0], item[2], item[3])
                            and self.memory.preferred(item[0], item[3]) != 0):
                        self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] 主码流软件解码仍无画面，改用子码流")
                        self._retries[idx] = _PreviewRetry(
                            item, 1, attempt, now, attempt + 1, stream_fallback=True)
                        continue
                    if waiting or (try_main and no_frame):
                        # All fallbacks share the normal per-recorder start budget.
                        disabled = self._sub_disabled(item[0], item[2], item[3])
                        detail = "无数据" if waiting else "软件解码仍无首帧"
                        if failure == NO_SUB:
                            detail = "不存在"
                            self.memory.observe(item[0], item[3], sub=False, missing=True)
                        elif failure == 57:
                            detail = "请求被拒绝"
                        self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] 子码流{detail}，改用主码流")
                        self._retries[idx] = _PreviewRetry(
                            item, 0, attempt, now, attempt + 1, stream_fallback=True, explicit_failure=disabled or failure == NO_SUB)
                        continue
                    stream = assignment.stream_type
                    if (not decode and self._detect and self._default_stream == AUTO_STREAM
                            and attempt and request.ready):
                        stream = 1 - stream
                    self.log_emitted.emit("WARN", f"[{item[1]} · {item[4]}] {reason}，第 {attempt + 1} 次恢复")
                    self._schedule_preview_retry(idx, item, stream,
                                                 request.retry_attempt if not request.observed else attempt, attempt + 1,
                                                 software_only=request.software_only, startup=not request.observed,
                                                 fallback=request.stream_fallback and stream == assignment.stream_type,
                                                 explicit=request.explicit_failure)
        self._update_stats()
        # Spread simultaneous failures across recorders without disturbing healthy tiles.
        active = self._starting_counts()
        budget = min(4, self._available_starts())
        for idx, retry in sorted(self._retries.items(), key=lambda pair: (pair[0] != self._zoomed_slot, pair[1].due)):
            if budget <= 0:
                break
            device = retry.item[0]
            if retry.due <= now and active[device] < self._limit(device):
                if retry.attempt or retry.stalls:
                    retry.due = self._budget.retry_after(device, now)
                    if retry.due > now:
                        continue
                self._retries.pop(idx)
                if self.play_in_slot(
                    idx, *retry.item, stream_type=retry.stream_type, retry_attempt=retry.attempt,
                    stalls=retry.stalls, stream_fallback=retry.stream_fallback, software_only=retry.software_only,
                    explicit_failure=retry.explicit_failure,
                ):
                    active[device] += 1
                    budget -= 1
                    starting = True
        if starting or any(r.due <= now + 1 for r in self._retries.values()):
            interval = 250
        elif self._retries or self._pending or any(not r.ready or r.recovery_seen for r in self._preview_requests.values()):
            interval = 1000
        else:
            interval = 2000 if self._stall_timeout >= 10 else 1000
        if self._health_timer.interval() != interval:
            self._health_timer.setInterval(interval)
        self._update_health_timer()

    def retry_failed_previews(self) -> None:
        now = monotonic()
        for retry in self._retries.values():
            retry.due = now
        self._check_previews()

    def play_channel_smart(self, device_id, device_name, user_id, channel_no, channel_name,
                           *, items=None, zoom=False):
        """Locate by recorder and native channel number without disturbing a healthy page."""
        key = (device_id, channel_no)
        playlist = self._playlist if items is None else items
        index = next((i for i, item in enumerate(playlist) if (item[0], item[3]) == key), None)
        if index is None:
            return False
        page, target = divmod(index, self._grid_size)
        moved = page != self._current_page
        changed = playlist != self._playlist
        if self.is_zoomed and (moved or target != self._zoomed_slot or index >= len(self._playlist)
                               or (self._playlist[index][0], self._playlist[index][3]) != key):
            self.exit_zoom()
        self._manual_stops.discard(key)
        if changed:
            self._playlist = playlist.copy()
        self._current_page = page
        self.select_slot(target)
        item = playlist[index]
        slot = self.slots[target]
        if moved or changed:
            self.apply_current_page()
        elif (item[2] >= 0 and not slot.assignment and target not in self._preview_requests
              and target not in self._retries and not any(i == target for i, _ in self._pending)):
            self._pending.append((target, item))
            if self._preview_active:
                self._preview_timer.start()
        if zoom and item[2] >= 0 and not self.is_zoomed:
            self.toggle_zoom(target)
        if self._highlight_seconds:
            slot.set_located(True)
            self._highlight.start(self._highlight_seconds * 1000)
        return True

    def stop_slot(self, slot_idx: int, reason="切换画面") -> None:
        self._zoom_changes.discard(slot_idx)
        if slot_idx >= len(self.slots):
            return
        self._retries.pop(slot_idx, None)
        slot = self.slots[slot_idx]
        if self._sound_request and self._sound_request[0] == slot_idx:
            self._cancel_sound_request()
        if self._sound_slot == slot_idx:
            self._clear_sound_slot()
        request = self._preview_requests.pop(slot_idx, None)
        if request is not None:
            if not self._closing:
                intentional = reason in ("翻页或通道变更", "切换画面", "回放暂停预览", "手动关闭")
                self.stream_stopped.emit((request.item[0], request.item[2], request.item[3]),
                                         request.ready and intentional)
                if request.ready:
                    self.reception_changed.emit()
            request.stop_reason = "退出" if self._closing else reason
            request.cancelled.set()
            if request.opened or request.future is None or not request.future.running():
                self._budget.release(request)
            if request.audio_future is not None:
                request.audio_future = self._audio_worker.submit(self._set_audio, request, None)
            self._submit_slot(slot_idx, self._stop_preview, slot_idx, request)
        slot.set_idle()
        if slot_idx == self._selected_slot:
            self.sound_state_changed.emit()

    def _stop_preview(self, idx: int, request: _PreviewStart) -> None:
        if request.handle >= 0:
            if request.audio_future is not None:
                try:
                    request.audio_future.result()
                except Exception as exc:
                    self.log_emitted.emit("WARN", f"关闭预览声音失败：{exc}")
            tag = f"[{request.item[1]} · {request.item[4]}] 句柄 {request.handle} · {request.stop_reason}"
            for attempt in range(2):
                try:
                    started = monotonic()
                    self.sdk.stop_realplay(request.handle)
                    self.log_emitted.emit("INFO", f"{tag} · 已停流 {(monotonic()-started)*1000:.0f} ms")
                    return
                except Exception as exc:
                    self.log_emitted.emit("WARN", f"{tag} · 停流失败 {attempt + 1}：{exc}")
                    if not attempt:
                        sleep(0.1)
            self._pending_release[idx] = request.handle

    def shutdown(self) -> None:
        if not self._closing:
            self.begin_shutdown()
            self.finish_shutdown()

    def begin_shutdown(self):
        self._closing = True
        self._slot_timer.stop()
        self._zoom_timer.stop()
        self.stop_all()

    def finish_shutdown(self):
        self._audio_worker.shutdown(wait=True)
        for worker in self._preview_workers:
            worker.shutdown(wait=True)

    def _close_slot(self, slot_idx: int) -> None:
        if self._zoom3d_slot == slot_idx:
            self.cancel_3d_zoom()
        assignment = self.slots[slot_idx].assignment
        if assignment is not None:
            self._manual_stops.add((assignment.device_id, assignment.channel_no))
        elif (request := self._preview_requests.get(slot_idx)) is not None:
            self._manual_stops.add((request.item[0], request.item[3]))
        elif (retry := self._retries.get(slot_idx)) is not None:
            self._manual_stops.add((retry.item[0], retry.item[3]))
        else:
            self._manual_stops.update((item[0], item[3]) for idx, item in self._pending if idx == slot_idx)
        self._pending = deque((idx, item) for idx, item in self._pending if idx != slot_idx)
        self.stats.issue(slot_idx, "手动关闭")
        self.stop_slot(slot_idx, "手动关闭")
        self._update_health_timer()

    def stop_all(self) -> None:
        self.stats.finish("退出" if self._closing else "停止或切换", monotonic())
        self.stats.activation = None
        self._stats_timer.stop()
        self.clear_location()
        self.cancel_3d_zoom()
        self._preview_timer.stop()
        self._pending.clear()
        self._manual_stops.clear()
        for i in range(self._grid_size):
            self.stop_slot(i)
        self.exit_zoom()
        self._playlist.clear()
        self._current_page = 0
        self._update_health_timer()
        self._emit_page_status()

    def stop_device_streams(self, device_id: str) -> None:
        self._disabled_substreams.pop(device_id, None)
        self._enabled_substreams.pop(device_id, None)
        if self._zoom3d_slot is not None:
            zoom_assignment = self.slots[self._zoom3d_slot].assignment
            if zoom_assignment is not None and zoom_assignment.device_id == device_id:
                self.cancel_3d_zoom()
        self._pending = deque((idx, item) for idx, item in self._pending if item[0] != device_id)
        for i in range(len(self.slots)):
            a = self.slots[i].assignment
            retry = self._retries.get(i)
            request = self._preview_requests.get(i)
            if ((a and a.device_id == device_id) or (retry and retry.item[0] == device_id)
                    or (request and request.item[0] == device_id)):
                self.stop_slot(i, "设备断开")
        self._update_health_timer()

    def rename_device(self, device_id: str, name: str) -> None:
        def renamed(item):
            return (device_id, name, *item[2:]) if item[0] == device_id else item

        self._playlist = [renamed(item) for item in self._playlist]
        self._pending = deque((idx, renamed(item)) for idx, item in self._pending)
        for request in (*self._preview_requests.values(), *self._retries.values()):
            request.item = renamed(request.item)
        for slot in self.slots:
            if slot.assignment and slot.assignment.device_id == device_id:
                slot.assignment.device_name = name
                slot.set_playing(slot.assignment)

    def rename_channel(self, device_id: str, channel_no: int, name: str) -> None:
        for slot in self.slots:
            a = slot.assignment
            if a and a.device_id == device_id and a.channel_no == channel_no:
                a.channel_name = name
                slot.set_playing(a)

    def set_playlist_and_play(self, items: list[PreviewItem], *, reset_page: bool = True, last_page=False) -> None:
        if not reset_page and items == self._playlist:
            return
        position = self._current_page * self._grid_size + self._selected_slot
        if (reset_page or position >= min(len(self._playlist), len(items))
                or (self._playlist[position][0], self._playlist[position][3]) != (items[position][0], items[position][3])):
            self.clear_location()
        self._playlist = items.copy()
        if reset_page:
            self._manual_stops.clear()
        self._current_page = 0 if reset_page else min(self._current_page, self.total_pages() - 1)
        if last_page:
            self._current_page = self.total_pages() - 1
        self.apply_current_page()

    @property
    def current_page(self) -> int:
        return self._current_page

    def total_pages(self) -> int:
        if not self._playlist:
            return 1
        return max(1, (len(self._playlist) + self._grid_size - 1) // self._grid_size)

    def prev_page(self) -> None:
        if not self._playlist:
            return
        total = self.total_pages()
        self.clear_location()
        self.exit_zoom()
        self._current_page = (self._current_page - 1) % total
        self._turn_page()

    def next_page(self) -> None:
        if not self._playlist:
            return
        total = self.total_pages()
        self.clear_location()
        self.exit_zoom()
        self._current_page = (self._current_page + 1) % total
        self._turn_page()

    def _turn_page(self):
        now = monotonic()
        rapid = now - self._last_page_turn < 0.25
        self._last_page_turn = now
        self.apply_current_page()
        if rapid and self._preview_timer.isActive():
            # Let repeated clicks replace the queue before starting obsolete pulls.
            self._preview_timer.start(90)

    def _update_stats(self):
        if self.stats.active:
            self.stats.update(self._preview_requests, monotonic())
        if not self.stats.active or self.stats.snapshot:
            self._stats_timer.stop()

    def _reuse_visible_slots(self, items):
        # Move complete widgets. Never rebind a live decoder to another HWND.
        if self.is_zoomed or self._sound_request or self._sound_slot is not None or not self._preview_active:
            return
        def identity(item):
            return item[0], item[2], item[3]

        eligible = {}
        for i, slot in enumerate(self.slots[:self._grid_size]):
            item = items[i] if i < len(items) else None
            req = self._preview_requests.get(i)
            if (i in self._retries or slot.located or i in self._pending_release
                    or (req and (not req.ready or not slot.assignment))
                    or (req and item and identity(req.item) == identity(item))):
                continue
            if not req and (slot.assignment or (i in self._slot_lanes and
                    not self._lane_tails[self._slot_lanes[i]].done())):
                continue
            eligible[i] = req
        if len(eligible) < 2 or not any(eligible.values()):
            return
        # Match once, then fill unmatched positions with the displaced widgets.
        # An empty or shortened page can still reuse a live source from the
        # previous page. Idle widgets participate only as displaced targets.
        sources = set(eligible)
        moves = {}
        for dst in eligible:
            if dst >= len(items):
                continue
            item = items[dst]
            if item[2] < 0 or item[3] < 0 or (item[0], item[3]) in self._manual_stops:
                continue
            if self.channel_guard and not self.channel_guard(item[0], item[2], item[3]):
                continue
            src = next((i for i in sources if eligible[i] and identity(eligible[i].item) == identity(item)
                        and eligible[i].stream_type == self._stream_for(dst, item)), None)
            if src is not None:
                moves[dst] = src
                sources.remove(src)
        if not moves:
            return
        # Close only open chains. Moving a widget twice would alias its HWND
        # into an idle cell and stop the reused stream when that cell clears.
        vacant = eligible.keys() - moves.keys()
        moves.update(zip(sorted(vacant - sources), sorted(sources - vacant), strict=True))
        widgets = {i: self.slots[i] for i in eligible}
        lanes = {i: self._slot_lanes.get(i) for i in eligible}
        for dst, src in moves.items():
            slot = self.slots[dst] = widgets[src]
            slot.slot_index = dst
            slot.set_selected(dst == self._selected_slot)
            if eligible[src]:
                self._preview_requests[dst] = eligible[src]
            else:
                self._preview_requests.pop(dst, None)
                slot.set_idle()
            if lanes[src] is not None:
                self._slot_lanes[dst] = lanes[src]
            else:
                self._slot_lanes.pop(dst, None)
        self._relayout()
        for dst in moves:
            self._fit_slot(self.slots[dst])
            self._update_load(dst)

    def _show_waiting(self, slot, item):
        if item[3] < 0:
            slot.title_label.setText("预留空位")
            slot.placeholder.setText("双击添加通道")
            return
        if item[2] < 0:
            slot.set_idle("离线")
        slot.title_label.setText(item[4])
        slot.title_label.setToolTip(f"{item[1]} · {item[4]}")

    def apply_current_page(self) -> None:
        self.cancel_3d_zoom()
        self._preview_timer.stop()
        self._pending.clear()
        start = self._current_page * self._grid_size
        page_items = self._playlist[start : start + self._grid_size]
        self._reuse_visible_slots(page_items)
        if self._preview_active:
            self.stats.begin(self._current_page, page_items, self._manual_stops, monotonic())
            if self.stats.active and not self.stats.snapshot:
                self._stats_timer.start(max(1, int(15100 - (monotonic()-self.stats.started)*1000)))
        for idx, slot in enumerate(self.slots[:self._grid_size]):
            item = page_items[idx] if idx < len(page_items) else None
            if item and item[3] < 0:  # Reserved wall position, never a vendor channel.
                self.stop_slot(idx)
                self._show_waiting(slot, item)
                continue
            if item and (item[0], item[3]) in self._manual_stops:
                self.stop_slot(idx)
                continue
            if (item and item[2] >= 0 and self.channel_guard
                    and not self.channel_guard(item[0], item[2], item[3])):
                self.stop_slot(idx, "授权已变更")
                continue
            a = slot.assignment
            if a and item and (a.device_id, a.user_id, a.channel_no) == (item[0], item[2], item[3]):
                if (a.device_name, a.channel_name) != (item[1], item[4]):
                    a.device_name, a.channel_name = item[1], item[4]
                    slot.set_playing(a)
                continue
            request = self._preview_requests.get(idx)
            if (item and request and not a and request.item[0] == item[0]
                    and request.item[2:4] == item[2:4]):
                request.item = item
                continue
            retry = self._retries.get(idx)
            if retry and item and retry.item[0] == item[0] and retry.item[2:4] == item[2:4]:
                retry.item = item
                slot.title_label.setText(item[4])
                continue
            if (item is None and slot.assignment is None
                    and idx not in self._preview_requests and idx not in self._retries):
                # Already idle; avoid repeated stylesheet and label churn on refreshes.
                continue
            self.stop_slot(idx, "翻页或通道变更")
            if item:
                self._show_waiting(slot, item)
                if item[2] >= 0:
                    self._pending.append((idx, item))
        for idx in range(len(self.slots), len(page_items)):
            item = page_items[idx]
            if item[2] >= 0 and item[3] >= 0 and (item[0], item[3]) not in self._manual_stops:
                self._pending.append((idx, item))
        if self._sound_devices and not self.is_zoomed:
            playable = [i for i, item in enumerate(page_items) if item and item[2] >= 0 and item[3] >= 0
                        and (item[0], item[3]) not in self._manual_stops]
            if playable and self._selected_slot not in playable:
                self.select_slot(playable[0])
        if self._preview_active and self._pending:
            self._preview_timer.start(1)
        self._update_health_timer()
        self._emit_page_status()
        self._update_stats()

    def _start_preview_batch(self) -> None:
        # Keep HWND preparation on the GUI thread, yielding between small batches.
        deadline = monotonic() + 0.004
        active = self._starting_counts()
        budget = self._available_starts()
        priority = self._zoomed_slot if self.is_zoomed else self._selected_slot
        if not self._locate_priority and not self.is_zoomed:
            # Keep the first visible channel first even while its old HWND drains.
            priority = self._pending[0][0] if self._pending else None
        def order(entry):
            idx = entry[0]
            lane = self._slot_lanes.get(idx)
            busy = lane is not None and not self._lane_tails[lane].done()
            return idx != priority, busy

        # Avoid reserving start capacity behind old stops when another HWND is free.
        candidates = sorted(self._pending, key=order)
        self._pending.clear()
        submitted = 0
        for idx, item in candidates:
            if idx in self._preview_requests or idx in self._retries:
                continue
            if (idx >= len(self.slots) or submitted >= budget or active[item[0]] >= self._limit(item[0])
                    or (submitted and monotonic() >= deadline)):
                self._pending.append((idx, item))
                continue
            if self.play_in_slot(idx, *item):
                active[item[0]] += 1
                submitted += 1
        if not self._pending:
            self._preview_timer.stop()
        else:
            cooling = all(item[0] in self._budget.cooldown for _, item in self._pending)
            self._preview_timer.setInterval(1 if submitted else (500 if cooling else 50))

    def _emit_page_status(self) -> None:
        total = self.total_pages()
        count = sum(item[3] >= 0 for item in self._playlist)
        self.page_state_changed.emit(f"{self._current_page + 1} / {total} 页 · {count} 路")

    def toggle_slot_stream(self, slot_idx: int) -> None:
        a = self.slots[slot_idx].assignment
        if a is None:
            return
        new_stream = 0 if a.stream_type == 1 else 1
        self.play_in_slot(
            slot_idx,
            a.device_id,
            a.device_name,
            a.user_id,
            a.channel_no,
            a.channel_name,
            stream_type=new_stream,
        )

    def capture_slot(self, slot_idx: int) -> Future | None:
        if self.level < Level.EXPORT or self._closing:
            return None
        a = self.slots[slot_idx].assignment
        if a is None or a.real_handle < 0:
            return None
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in f"{a.device_name}_{a.channel_name}")
        out_path = self.capture_dir / f"{safe_name}_{ts}.bmp"
        if self.channel_guard and not self.channel_guard(a.device_id, a.user_id, a.channel_no):
            return None
        return self._submit_slot(slot_idx, self._capture_preview, a.real_handle, out_path)

    def _capture_preview(self, handle: int, out_path: Path) -> Path | None:
        try:
            if self.level < Level.EXPORT:
                return None
            self.sdk.capture_realplay_bmp(handle, out_path)
            self.log_emitted.emit("INFO", f"抓图已保存：{out_path}")
            return out_path
        except Exception as exc:
            self.log_emitted.emit("ERROR", f"抓图失败：{exc}")
            return None

    def _on_ptz_requested(self, slot_idx: int) -> None:
        if self.level < Level.ADMIN:
            return
        assignment = self.slots[slot_idx].assignment
        if assignment is not None:
            self.ptz_requested.emit(assignment.device_id, assignment.channel_no)

    def _on_playback_requested(self, slot_idx: int) -> None:
        if self.level < Level.PLAYBACK:
            return
        a = self.slots[slot_idx].assignment
        if a is not None:
            self.playback_jump_requested.emit(a.device_id, a.channel_no)
