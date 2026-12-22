from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QVBoxLayout, QWidget

from app.config import AppConfig, WallLayout
from app.device_manager import DeviceManager
from app.ui.video_grid import VideoGridWidget
from app.ui.shutdown import close_session


class WallWindow(QMainWindow):
    """View-only session for a single authenticated layout."""

    def __init__(self, sdk, config: AppConfig, wall: WallLayout, parent=None, *, admin_manager: DeviceManager | None = None, session_current=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.switch_login = False
        self._closing = False
        self._session_current = session_current
        self._watch = QTimer(self, interval=500)
        if session_current:
            self._watch.timeout.connect(self._check_session)
            self._watch.start()
        self._login_timer = QTimer(self, singleShot=True, interval=350)
        self._login_timer.timeout.connect(self._connect_more)
        self._deferred = []
        self._wall = wall
        self._positions = wall.positions
        self._indices = {}
        for i, ref in enumerate(self._positions):
            if ref:
                self._indices.setdefault(ref.device_id, []).append(i)
        self._items = [("", "", -1, -1, "")] * len(self._positions)
        self._unknown = set()
        self._authorized = frozenset((channel.device_id, channel.channel_no) for channel in wall.channels)
        self._devices = {device.id: device for device in config.devices
                         if device.enabled and device.id in self._indices}
        self.device_manager = DeviceManager(sdk, self)
        self.device_manager.device_updated.connect(self._refresh)
        # Admin previews borrow existing logins only. The preview owns all other
        # connections and every video handle it opens.
        self._admin = admin_manager if parent is not None else None
        self._borrowed = {key for key in self._devices if self._admin and self._admin.is_requested(key)}
        if self._borrowed:
            self._admin.device_updated.connect(self._refresh)
        self.setWindowTitle(f"{wall.name} · QuickReplay")
        self.resize(1200, 760)
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        self.toolbar = QFrame()
        self.toolbar.setObjectName("ToolbarCard")
        toolbar = QHBoxLayout(self.toolbar)
        name = QLabel(wall.name)
        name.setTextFormat(Qt.TextFormat.PlainText)
        toolbar.addWidget(name)
        toolbar.addStretch()
        self.online_label = QLabel()
        toolbar.addWidget(self.online_label)
        self.rotation = QTimer(self, interval=wall.rotation_seconds * 1000)
        self.rotation.timeout.connect(self._rotate_page)
        self.rotation_button = QPushButton("暂停轮巡")
        self.rotation_button.clicked.connect(self._toggle_rotation)
        self.rotation_button.setVisible(bool(wall.rotation_seconds and wall.page_count > 1))
        toolbar.addWidget(self.rotation_button)
        self.page_label = QLabel()
        self.prev_page = QPushButton("上一页")
        self.next_page = QPushButton("下一页")
        retry = QPushButton("刷新连接")
        self.fullscreen = QPushButton("全屏")
        logout = QPushButton("关闭预览" if parent is not None else "切换登录")
        for item in (self.page_label, self.prev_page, self.next_page, retry, self.fullscreen, logout):
            toolbar.addWidget(item)
        root.addWidget(self.toolbar)

        self.grid = VideoGridWidget(sdk, Path(config.capture_dir), self,
                                    authorize_preview=self._can_preview, grid_size=wall.layout or wall.page_size)
        root.addWidget(self.grid, 1)
        self.device_manager.visible_devices = self.grid.visible_devices
        if callable(getattr(sdk, "log_preview", None)):
            self.grid.log_emitted.connect(sdk.log_preview)
            self.device_manager.log_emitted.connect(sdk.log_preview)
        self.grid.configure_streams(config, self.device_manager)
        self.grid.reception_changed.connect(self._update_online_count)
        self.device_manager.stream_info.connect(self.grid.accept_stream_info)
        if self._borrowed:
            for key in self._borrowed:
                if key in self._admin.ratios:
                    self.device_manager.ratios[key] = self._admin.ratios[key]
            self._admin.stream_info.connect(self._borrowed_stream_info)
        self.grid.set_preview_mode(config.preview_mode)
        source = config.collection(wall.source_view) if wall.source_view else None
        stream = source.stream_type if source and wall.stream_type == -1 else wall.stream_type
        if stream == -1:
            stream = config.stream_type
        self.grid.set_default_stream(stream, config.auto_stream_grid)
        self.grid.page_state_changed.connect(self._page_changed)
        self.prev_page.clicked.connect(lambda: self._turn_page(False))
        self.next_page.clicked.connect(lambda: self._turn_page(True))
        retry.clicked.connect(self._reconnect)
        self.fullscreen.clicked.connect(self._toggle_fullscreen)
        logout.clicked.connect(self._logout)
        self._fullscreen_shortcut = QShortcut(QKeySequence("F11"), self, activated=self._toggle_fullscreen)
        self._escape_shortcut = QShortcut(QKeySequence("Esc"), self, activated=self._escape)
        self._toolbar_timer = QTimer(self, interval=100)
        self._toolbar_timer.timeout.connect(self._update_toolbar)
        self._refresh()
        if wall.start_fullscreen and parent is None:
            QTimer.singleShot(0, self, self._enter_fullscreen)
        QTimer.singleShot(0, self, self._connect)
        if wall.rotation_seconds and wall.page_count > 1:
            self.rotation.start()

    def _enter_fullscreen(self) -> None:
        if not self._closing and not self.isFullScreen():
            self._toggle_fullscreen()

    def _turn_page(self, forward: bool) -> None:
        if forward:
            self.grid.next_page()
        else:
            self.grid.prev_page()
        if self.rotation.isActive():
            self.rotation.start()

    def _rotate_page(self) -> None:
        if (self.rotation.isActive() and not self._closing and self.isVisible()
                and not self.isMinimized() and not self.grid.is_zoomed):
            self.grid.next_page()

    def _toggle_rotation(self) -> None:
        if self.rotation.isActive():
            self.rotation.stop()
            self.rotation_button.setText("继续轮巡")
        elif self._wall.rotation_seconds and self.grid.total_pages() > 1:
            self.rotation.start()
            self.rotation_button.setText("暂停轮巡")

    def _borrowed_stream_info(self, device, user, flags):
        if device in self._borrowed and not self._closing:
            self.device_manager.ratios[device] = (user, getattr(flags, "ratios", {}))
            self.grid.accept_stream_info(device, user, flags)

    def _session(self, device_id: str):
        manager = self._admin if device_id in self._borrowed else self.device_manager
        return manager.get_session(device_id)

    def _check_session(self):
        if not self._closing and self._session_current and not self._session_current():
            self.close()

    def _can_preview(self, device_id: str, user_id: int, channel_no: int) -> bool:
        if self._closing or device_id not in self._devices or (device_id, channel_no) not in self._authorized:
            return False
        if self._session_current and not self._session_current():
            return False
        session = self._session(device_id)
        return (
            session.status == "online" and user_id >= 0 and session.user_id == user_id
            and any(channel.channel_no == channel_no and channel.online for channel in session.channels)
        )

    def _connect(self) -> None:
        if self._closing or (self._session_current and not self._session_current()):
            return
        self._deferred = [key for key in self._indices if key in self._devices and key not in self._borrowed]
        self._connect_visible()

    def _connect_visible(self):
        if self._closing or not self._deferred or (self._session_current and not self._session_current()):
            return
        size = self.grid.grid_size
        start = self.grid.current_page * size
        visible = {ref.device_id for ref in self._positions[start:start+size] if ref}
        targets = [self._devices[k] for k in self._deferred if k in visible]
        self._deferred = [k for k in self._deferred if k not in visible]
        self.device_manager.connect_all(targets)
        if self._deferred and not self._login_timer.isActive():
            self._login_timer.start()

    def _connect_more(self):
        if self._closing or (self._session_current and not self._session_current()):
            return
        batch, self._deferred = self._deferred[:4], self._deferred[4:]
        self.device_manager.connect_all([self._devices[key] for key in batch])
        if self._deferred:
            self._login_timer.start()

    def _reconnect(self) -> None:
        self.device_manager.refresh_connections()
        if self._borrowed:
            self._admin.refresh_connections(self._borrowed)
        self.grid.retry_failed_previews()

    def _refresh(self, _device_id: str = "") -> None:
        if self._closing or (_device_id and _device_id not in self._devices):
            return
        for key in ([_device_id] if _device_id else self._indices):
            device = self._devices.get(key)
            session = self._session(key) if device else None
            channels = {ch.channel_no: ch for ch in session.channels} if session else {}
            for index in self._indices[key]:
                ref = self._positions[index]
                name = device.name if device else "设备停用或已移除"
                channel = channels.get(ref.channel_no)
                user = -1
                label = ref.label or f"通道 {ref.channel_no}"
                self._unknown.discard(index)
                if channel and device:
                    label = device.channel_label(channel)
                    if session.status == "online" and channel.online:
                        user = session.user_id
                        if not channel.status_known and not session.is_camera(device):
                            self._unknown.add(index)
                self._items[index] = (key, name, user, ref.channel_no, label)
        self._update_online_count()
        self.grid.set_playlist_and_play(self._items, reset_page=False)

    def _update_online_count(self):
        receiving = self.grid.receiving_channels()
        unknown = sum((self._items[i][0], self._items[i][2], self._items[i][3]) not in receiving
                      for i in self._unknown)
        online = sum(item[2] >= 0 for item in self._items) - unknown
        suffix = f" · 未知 {unknown}" if unknown else ""
        self.online_label.setText(f"通道在线 {online}/{len(self._wall.channels)}{suffix}")
        self.online_label.setToolTip("优先使用通道状态，未知时依据独立摄像头登录或当前预览收流情况判断。")

    def _page_changed(self, label: str) -> None:
        self.page_label.setText(label)
        if self._deferred:
            self._connect_visible()
        paged = self.grid.total_pages() > 1
        self.prev_page.setEnabled(paged)
        self.next_page.setEnabled(paged)

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._toolbar_timer.stop()
            self.fullscreen.setText("全屏")
            self.toolbar.show()
            if self._was_maximized:
                self.showMaximized()
            else:
                self.showNormal()
            return
        self._was_maximized = self.isMaximized()
        self.fullscreen.setText("退出全屏")
        self.toolbar.hide()
        self.centralWidget().layout().activate()
        self.layout().activate()
        self.showFullScreen()
        self._toolbar_timer.start()

    def _update_toolbar(self) -> None:
        if not self.isFullScreen():
            return
        pos = self.mapFromGlobal(QCursor.pos())
        bottom = self.toolbar.mapTo(self, QPoint(0, self.toolbar.height() - 1)).y()
        threshold = bottom + 1 if self.toolbar.isVisible() else 6
        self.toolbar.setVisible(self.isActiveWindow() and self.rect().contains(pos) and pos.y() < threshold)

    def _escape(self) -> None:
        if not self.grid.exit_zoom() and self.isFullScreen():
            self._toggle_fullscreen()

    def _logout(self) -> None:
        self.switch_login = self.parentWidget() is None
        self.close()

    def closeEvent(self, event) -> None:
        if self._closing:
            event.ignore()
            return
        self._watch.stop()
        self._login_timer.stop()
        self._closing = True
        self.rotation.stop()
        self._toolbar_timer.stop()
        close_session(self, self.grid, self.device_manager)
        super().closeEvent(event)
