from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QCursor, QKeySequence, QShortcut
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QVBoxLayout, QWidget

from app.config import GRID_SIZES, AppConfig, WallLayout
from app.device_manager import DeviceManager
from app.ui.video_grid import VideoGridWidget


class WallWindow(QMainWindow):
    """View-only session for a single authenticated layout."""

    def __init__(self, sdk, config: AppConfig, wall: WallLayout, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.switch_login = False
        self._closing = False
        self._wall = wall
        self._authorized = frozenset((channel.device_id, channel.channel_no) for channel in wall.channels)
        self._devices = {device.id: device for device in config.devices
                         if device.enabled and any(ref.device_id == device.id for ref in wall.channels)}
        self.device_manager = DeviceManager(sdk, self)
        self.device_manager.device_updated.connect(self._refresh)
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
        self.page_label = QLabel()
        self.prev_page = QPushButton("上一页")
        self.next_page = QPushButton("下一页")
        retry = QPushButton("刷新连接")
        self.fullscreen = QPushButton("全屏")
        logout = QPushButton("关闭预览" if parent is not None else "切换登录")
        for item in (self.page_label, self.prev_page, self.next_page, retry, self.fullscreen, logout):
            toolbar.addWidget(item)
        root.addWidget(self.toolbar)

        self.grid = VideoGridWidget(sdk, Path(config.capture_dir), self, authorize_preview=self._can_preview)
        root.addWidget(self.grid, 1)
        size = wall.grid_size or next((size for size in GRID_SIZES if size >= len(wall.channels)), GRID_SIZES[-1])
        self.grid.set_grid_size(size)
        self.grid.set_default_stream(config.stream_type)
        self.grid.page_state_changed.connect(self._page_changed)
        self.prev_page.clicked.connect(self.grid.prev_page)
        self.next_page.clicked.connect(self.grid.next_page)
        retry.clicked.connect(self._reconnect)
        self.fullscreen.clicked.connect(self._toggle_fullscreen)
        logout.clicked.connect(self._logout)
        self._fullscreen_shortcut = QShortcut(QKeySequence("F11"), self, activated=self._toggle_fullscreen)
        self._escape_shortcut = QShortcut(QKeySequence("Esc"), self, activated=self._escape)
        self._toolbar_timer = QTimer(self, interval=100)
        self._toolbar_timer.timeout.connect(self._update_toolbar)
        self._refresh()
        QTimer.singleShot(0, self, self._connect)

    def _can_preview(self, device_id: str, user_id: int, channel_no: int) -> bool:
        if self._closing or device_id not in self._devices or (device_id, channel_no) not in self._authorized:
            return False
        session = self.device_manager.get_session(device_id)
        return (
            session.status == "online" and user_id >= 0 and session.user_id == user_id
            and any(channel.channel_no == channel_no and channel.online for channel in session.channels)
        )

    def _connect(self) -> None:
        if not self._closing:
            self.device_manager.connect_all(list(self._devices.values()))

    def _reconnect(self) -> None:
        self.device_manager.refresh_connections()
        self.grid.retry_failed_previews()

    def _refresh(self, _device_id: str = "") -> None:
        if self._closing:
            return
        items = []
        channels_by_device = {
            device_id: {channel.channel_no: channel for channel in self.device_manager.get_session(device_id).channels}
            for device_id in self._devices
        }
        for ref in self._wall.channels:
            device = self._devices.get(ref.device_id)
            label = ref.label or f"通道 {ref.channel_no}"
            device_name = device.name if device is not None else "设备停用或已移除"
            channel = channels_by_device.get(ref.device_id, {}).get(ref.channel_no)
            user_id = -1
            if device is not None and channel is not None:
                label = device.channel_label(channel)
                session = self.device_manager.get_session(device.id)
                if session.status == "online" and channel.online:
                    user_id = session.user_id
            items.append((ref.device_id, device_name, user_id, ref.channel_no, label))
        self.grid.set_playlist_and_play(items, reset_page=False)

    def _page_changed(self, label: str) -> None:
        self.page_label.setText(label)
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
        self._closing = True
        self._toolbar_timer.stop()
        self.grid.shutdown()
        self.device_manager.shutdown()
        super().closeEvent(event)
