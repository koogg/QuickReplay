from __future__ import annotations

from dataclasses import fields, replace
from datetime import datetime
from time import monotonic
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QInputDialog,
    QMainWindow,
    QLineEdit,
    QToolTip,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStyle,
    QSystemTrayIcon,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import autostart
from app.app_info import load_app_info
from app.layouts import Layout
from app.ui.layout_editor import grid_choices
from app.ui.tree_state import TreeState
from app.ui.window_state import WindowState
from app.config import AUTO_STREAM, AppConfig, ConfigStore, DeviceConfig, WallChannel, WallLayout, prune_grants
from app.ui.live_views import ChannelTree, LiveViews
from app.device_manager import DeviceManager
from app.hcnetsdk import HikSDK
from app import diagnostics
from app.runtime_logs import RuntimeLogs
from app.device_sdk import DeviceSDK
from app.ui.patrol import Patrol
from app.ui.device_dialog import DeviceDialog, device_management_url
from app.ui.device_time_dialog import DeviceTimeDialog
from app.ui.theme import apply_theme, status_color
from app.ui.video_grid import VideoGridWidget
from app.ui.shutdown import close_session
from app.ui.icons import app_icon, icon
from app.permissions import Access, LABELS, Level
from app.ui.password_dialog import SecurityDialog, request_manage_password


class MainWindow(QMainWindow):
    """Main desktop surveillance client window."""

    def __init__(
        self, sdk: HikSDK | DeviceSDK, store: ConfigStore, config: AppConfig, logs: RuntimeLogs | None = None,
        *, admin_authenticated: bool = False, minimize_to_tray: bool = False, viewer=None,
    ):
        super().__init__()
        self.sdk = sdk
        self.store = store
        self.config = config
        self.logs = logs
        self.device_manager = DeviceManager(sdk, self)
        self._view_source = None
        self._view_positions = {}
        self._auto_preview = True
        self._pending_location: tuple[WallChannel, bool] | None = None
        self._active_device_id: str | None = None
        self._closing = False
        self._minimize_to_tray = minimize_to_tray
        self._tray_icon: QSystemTrayIcon | None = None
        self._exit_requested = False
        self.switch_login = False
        self.access = Access(self, config, admin_authenticated, viewer)
        if self.access.restricted:
            self.device_manager.allowed_channels = frozenset(viewer.channels)
            self.device_manager.session_valid = store.session_current
            self._session_timer = QTimer(self, interval=1000)
            self._session_timer.timeout.connect(self._validate_session)
            self._session_timer.start()
        self._recent_logs: list[str] = []
        self._log_refresh = QTimer(self, interval=120, singleShot=True)
        self._log_refresh.timeout.connect(self._render_log)

        self.app_title, self.app_version = load_app_info()
        self.setWindowTitle(f"{self.app_title}  v{self.app_version}")
        self.setWindowIcon(app_icon())
        self.resize(1380, 860)

        self._build_ui()
        self._layout_state = WindowState(self.tree_state.settings)
        self._layout_state.restore(self)
        self._layout_timer = QTimer(self, singleShot=True, interval=600)
        self._layout_timer.timeout.connect(self._save_layout)
        self.main_split.splitterMoved.connect(self._schedule_layout_save)
        self.device_manager.visible_devices = self._visible_devices
        self._previous_preferences = {}
        self._preference_timer = QTimer(self, singleShot=True, interval=750)
        self._preference_timer.timeout.connect(self._flush_preferences)
        self._tree_refresh = QTimer(self, singleShot=True, interval=120)
        self._dirty_devices = set()
        self._recent_streams = {}
        self._recent_timer = QTimer(self, interval=1000)
        self._recent_timer.timeout.connect(self._expire_streams)
        self.video_grid.stream_stopped.connect(self._remember_stream)
        self._tree_refresh.timeout.connect(self._refresh_tree_nodes)
        self.video_grid.reception_changed.connect(self._schedule_tree_refresh)
        self._wheel_delta = 0
        self._fullscreen_toolbar_timer = QTimer(self)
        self._fullscreen_toolbar_timer.setInterval(100)
        self._fullscreen_toolbar_timer.timeout.connect(self._update_fullscreen_toolbar)
        self._bind_signals()
        if self.access.restricted:
            self.views.restore_personal()
        self.access.changed.connect(self._apply_access)
        self._apply_access()
        self._rebuild_device_tree()

        if (self.views.personal or self.config.startup_connect_mode() != "none") and any(d.enabled for d in self.config.devices):
            QTimer.singleShot(0, self, self._connect_on_start)

    def _visible_devices(self):
        if self.workspace_stack.currentIndex() == 1 and self._playback_panel:
            return {key for key, _ in self._playback_panel._playback_channels}
        return self.video_grid.visible_devices() | {self._active_device_id}

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        self._playback_panel: PlaybackPanel | None = None

        # Center splitter: shared device tree on the left, workspace on the right
        main_split = self.main_split = QSplitter(Qt.Orientation.Horizontal)
        main_split.setHandleWidth(6)
        main_split.setChildrenCollapsible(False)

        side_panel = self.side_panel = QFrame()
        side_panel.setObjectName("SidePanel")
        side_panel.setMinimumWidth(280)
        side_panel.setMaximumWidth(600)
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(8, 8, 8, 8)
        side_layout.setSpacing(8)

        dev_btn_row = QHBoxLayout()
        dev_btn_row.setSpacing(6)
        self.add_dev_btn = QPushButton(icon("plus", accent=True), "添加设备")
        self.add_dev_btn.setProperty("accent", True)
        self.add_dev_btn.clicked.connect(self._on_add_device)

        group_btn = QPushButton(icon("folder"), "分组管理")
        self.group_menu = QMenu(group_btn)
        self.group_menu.addAction(icon("folder-add"), "新建分组", self._on_add_group)
        self._add_group_actions(self.group_menu)
        self.group_menu.addAction(icon("ordered-list"), "录像机排序…", self._on_order_devices)
        group_btn.setMenu(self.group_menu)

        self.group_btn = group_btn
        self.security_btn = QPushButton(icon("lock"), "")
        self.security_btn.setFixedWidth(34)
        self.security_btn.setToolTip("软件设置 · 启动、预览、回放、下载、账号与维护")
        self.security_btn.clicked.connect(self._on_security_settings)

        dev_btn_row.addWidget(self.add_dev_btn, 1)
        dev_btn_row.addWidget(group_btn)
        dev_btn_row.addWidget(self.security_btn)
        side_layout.addLayout(dev_btn_row)

        self.import_dev_btn = QPushButton("导入设备")
        self.import_dev_btn.setToolTip("下载 Excel 模板，批量导入设备")
        self.import_dev_btn.clicked.connect(self._on_import_devices)
        transfer_row = QHBoxLayout()
        transfer_row.addWidget(self.import_dev_btn, 1)
        self.export_dev_btn = QPushButton("导出设备")
        self.export_dev_btn.setToolTip("导出全部设备到 Excel，不含密码和码流解密密钥")
        self.export_dev_btn.clicked.connect(self._on_export_devices)
        transfer_row.addWidget(self.export_dev_btn, 1)
        side_layout.addLayout(transfer_row)
        self.switch_login_btn = QPushButton("切换登录")
        self.switch_login_btn.setVisible(self.config.account_mode)
        self.switch_login_btn.clicked.connect(self._switch_login)
        side_layout.addWidget(self.switch_login_btn)

        self.tree_search = QLineEdit()
        self.tree_search.setPlaceholderText("搜索设备、通道名称、编号或 IP")
        self.tree_search.setClearButtonEnabled(True)
        self.tree_search.setToolTip("Ctrl+F 搜索，可输入通道编号、设备 IP 或收藏组名称")
        search_row = QHBoxLayout()
        search_row.addWidget(self.tree_search, 1)
        self.hidden_btn = QPushButton("隐藏通道")
        self.hidden_btn.clicked.connect(self._manage_hidden_channels)
        search_row.addWidget(self.hidden_btn)
        side_layout.addLayout(search_row)
        self._show_hidden = set()
        self.device_tree = ChannelTree()
        self.device_tree.setHeaderLabels(["设备 / 通道", "状态"])
        header = self.device_tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.device_tree.setAlternatingRowColors(True)
        self.device_tree.setMinimumHeight(120)
        self.device_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.device_tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        self.tree_state = TreeState(self.device_tree, self.store, self.config)
        self.device_tree.itemDoubleClicked.connect(self._on_tree_double_clicked)
        self.device_tree.currentItemChanged.connect(self._select_idle_recorder)
        self.device_tree.devices_dropped.connect(self._move_devices_to_group, Qt.ConnectionType.QueuedConnection)
        side_layout.addWidget(self.device_tree, 1)
        self.tree_search.textChanged.connect(self._filter_tree)
        QShortcut(QKeySequence("Ctrl+F"), self, activated=self._focus_search)

        self.hint_lbl = QLabel("按住 Ctrl 单击多选设备，拖到分组名称即可移组。双击通道查看，双击视频放大或还原。")
        self.hint_lbl.setProperty("muted", True)
        self.hint_lbl.setWordWrap(True)
        side_layout.addWidget(self.hint_lbl)

        main_split.addWidget(side_panel)

        # Right workspace stack
        self.workspace_stack = QStackedWidget()

        # Page 0: Live monitoring
        live_page = QWidget()
        live_layout = QVBoxLayout(live_page)
        live_layout.setContentsMargins(0, 0, 0, 0)
        live_layout.setSpacing(6)

        live_toolbar = self.live_toolbar = QFrame()
        live_toolbar.setObjectName("ToolbarCard")
        toolbar_rows = QVBoxLayout(live_toolbar)
        toolbar_rows.setContentsMargins(0, 0, 0, 0)
        toolbar_rows.setSpacing(0)
        lt_layout = QHBoxLayout()
        toolbar_rows.addLayout(lt_layout)
        lt_layout.setContentsMargins(10, 6, 10, 6)
        lt_layout.setSpacing(6)

        self.preview_all_btn = QPushButton(icon("video-camera", accent=True), "预览当前设备")
        self.preview_all_btn.setProperty("accent", True)
        self.preview_all_btn.clicked.connect(self._on_preview_all)

        self.stop_all_preview_btn = QPushButton(icon("stop"), "停止预览")
        self.stop_all_preview_btn.clicked.connect(self._on_stop_all_preview)

        view_row = QHBoxLayout()
        view_row.setContentsMargins(10, 5, 10, 0)
        toolbar_rows.insertLayout(0, view_row)
        view_row.addWidget(self.preview_all_btn)
        view_row.addWidget(self.stop_all_preview_btn)
        self.views = LiveViews(self, view_row)
        view_row.addStretch()
        lt_layout.addSpacing(8)
        self.grid_combo = QComboBox()
        self.grid_combo.setMaximumWidth(215)
        lt_layout.addWidget(self.grid_combo)

        lt_layout.addSpacing(8)
        self.stream_pref_btn = QPushButton(icon("swap"), "")
        self.stream_pref_btn.clicked.connect(self._on_toggle_preview_stream)
        self.stream_pref_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.stream_pref_btn.customContextMenuRequested.connect(self._stream_menu)
        lt_layout.addWidget(self.stream_pref_btn)

        self.preview_sound_btn = QPushButton(icon("audio-muted"), "开启声音")
        self.preview_sound_btn.clicked.connect(lambda: self.video_grid.toggle_selected_sound())
        lt_layout.addWidget(self.preview_sound_btn)

        lt_layout.addStretch(1)

        self.prev_page_btn = QPushButton(icon("left"), "")
        self.next_page_btn = QPushButton(icon("right"), "")
        for button, label in ((self.prev_page_btn, "上一页"), (self.next_page_btn, "下一页")):
            button.setAccessibleName(label)
            button.setToolTip(label)
            button.setFixedWidth(32)
        self.page_label = QLabel("1 / 1 页 · 0 路")
        self.page_label.setProperty("muted", True)
        lt_layout.addWidget(self.page_label)
        lt_layout.addWidget(self.prev_page_btn)
        lt_layout.addWidget(self.next_page_btn)
        self.fullscreen_btn = QPushButton(icon("fullscreen"), "全屏")
        self.fullscreen_btn.setToolTip("F11 全屏，Esc 返回。多画面全屏下滚轮翻页，中键开始或暂停轮巡。")
        self.fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        lt_layout.addWidget(self.fullscreen_btn)

        live_layout.addWidget(live_toolbar)

        self.video_grid = VideoGridWidget(self.sdk, Path(self.config.capture_dir), self, grid_size=self.config.default_grid)
        if self.access.restricted:
            self.video_grid.channel_guard = self.device_manager.channel_allowed
        self.patrol = Patrol(self, lt_layout)
        self._rotation = self.patrol.timer
        self.video_grid.view_action.connect(self.views.edit)
        self.video_grid.favorite_menu.connect(self.views.favorite_menu)
        self.video_grid.configure_streams(self.config, self.device_manager)
        self.device_manager.stream_info.connect(self.video_grid.accept_stream_info)
        self.video_grid.set_preview_mode(self.config.preview_mode)
        self.video_grid.set_default_stream(self.config.stream_type, self.config.auto_stream_grid)
        self.prev_page_btn.clicked.connect(lambda: self._turn_preview_page(-1))
        self.next_page_btn.clicked.connect(lambda: self._turn_preview_page(1))
        live_layout.addWidget(self.video_grid, 1)

        self._update_grid_choice()
        self._update_stream_button()
        self.grid_combo.activated.connect(lambda _: self._on_grid_changed(self.grid_combo.currentData()))
        self.workspace_stack.addWidget(live_page)

        main_split.addWidget(self.workspace_stack)
        main_split.setStretchFactor(0, 0)
        main_split.setStretchFactor(1, 1)
        main_split.setSizes([300, 1080])

        root.addWidget(main_split, 1)

        status = self.statusBar()
        status.setSizeGripEnabled(False)
        self.status_label = QLabel("就绪")
        self.status_label.setProperty("muted", True)
        self.log_label = QLabel("")
        self.log_label.setProperty("muted", True)
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.log_label)
        self.download_button = QPushButton(icon("download"), "下载任务")
        self.download_button.clicked.connect(lambda: self.can_export and self.playback_panel.exports.show_tasks())
        status.addPermanentWidget(self.download_button)
        self.lock_btn = QPushButton(icon("lock"), "")
        self.lock_btn.clicked.connect(self._toggle_access)
        status.addPermanentWidget(self.lock_btn)
        self.lock_switch = QPushButton("切换登录")
        self.lock_switch.clicked.connect(self._switch_login)
        status.addPermanentWidget(self.lock_switch)

        self.fullscreen_shortcut = QShortcut(QKeySequence("F11"), self)
        self.fullscreen_shortcut.activated.connect(self._toggle_fullscreen)
        self.escape_shortcut = QShortcut(QKeySequence("Esc"), self)
        self.escape_shortcut.activated.connect(self._on_escape)

    @property
    def playback_panel(self) -> PlaybackPanel:
        if self._playback_panel is None:
            from app.ui.playback_panel import PlaybackPanel
            panel = PlaybackPanel(self.sdk, self.device_manager, Path(self.config.export_dir),
                                  Path(self.config.capture_dir), self)
            self._playback_panel = panel
            if self.access.restricted:
                panel.channel_guard = panel.exports.channel_guard = self.device_manager.channel_allowed
                panel.exports.recover_button.hide()
            panel.set_access(self.access.level)
            self._layout_state.restore_details(panel)
            panel.details_splitter.splitterMoved.connect(self._schedule_layout_save)
            panel.details_btn.pressed.connect(self._save_layout)
            panel.download_workers = self.config.download_workers
            panel.split_minutes = self.config.split_minutes
            panel.aspect_mode = self.config.aspect_mode
            self.device_manager.stream_info.connect(lambda *_: panel.fit_surfaces())
            panel.filter_pane.hide()
            side = self.side_panel.layout()
            side.insertWidget(side.indexOf(self.hint_lbl), panel.filter_pane)
            self.workspace_stack.addWidget(panel)
            panel.set_fullscreen(self.isFullScreen())
            panel.log_emitted.connect(self._append_log)
            panel.fullscreen_requested.connect(self._toggle_fullscreen)
            panel.live_requested.connect(lambda: self._switch_tab(0))
            panel.exports.exit_ready.connect(lambda: QTimer.singleShot(0, self._finish_download_exit))
            panel.exports.count_changed.connect(
                lambda count: self.download_button.setText(f"下载任务 ({count})" if count else "下载任务")
            )
        return self._playback_panel

    def _bind_signals(self) -> None:
        self.device_manager.device_updated.connect(self._on_device_updated)
        self.device_manager.rename_finished.connect(self._on_rename_finished)
        self.device_manager.log_emitted.connect(self._append_log)
        self.video_grid.log_emitted.connect(self._append_log)
        self.video_grid.channel_clicked.connect(self._select_channel_in_tree)
        self.video_grid.page_state_changed.connect(self.page_label.setText)
        self.video_grid.playback_jump_requested.connect(self._jump_to_playback)
        self.video_grid.ptz_requested.connect(self._open_ptz)
        self._preview_page = self.video_grid.current_page
        self.video_grid.page_state_changed.connect(self._update_paging)
        self._update_paging()
        self.video_grid.sound_state_changed.connect(self._update_preview_sound_button)
        self.video_grid.sound_error.connect(self._show_preview_sound_error)
        self._update_preview_sound_button()

    def _show_preview_sound_error(self, message: str) -> None:
        button = self.preview_sound_btn
        QToolTip.showText(button.mapToGlobal(QPoint(0, button.height())), message, button)

    def _update_preview_sound_button(self) -> None:
        available, active = self.video_grid.selected_sound_state()
        button = self.preview_sound_btn
        button.setEnabled(available)
        if self.video_grid.sound_is_pending():
            button.setText("取消开声")
        else:
            button.setText("关闭声音" if active else "开启声音")
        button.setIcon(icon("sound" if active else "audio-muted", accent=active))
        button.setToolTip("本次登录按设备记住预览声音，跟随选中画面，一次监听一路。仅视频通道保持静音。")
        button.setProperty("accent", active)
        button.style().unpolish(button)
        button.style().polish(button)

    def _neighbor_device(self, step):
        if self.views.current or not self._auto_preview or not self._active_device_id:
            return None
        groups = {name: i for i, name in enumerate(self.config.group_names())}
        devices = sorted(self.config.devices, key=lambda d: groups.get(d.group.strip() or self.config.default_group, 0))
        index = next((i for i, d in enumerate(devices) if d.id == self._active_device_id), None)
        if index is None:
            return None
        for distance in range(1, len(devices)):
            dev = devices[(index + step * distance) % len(devices)]
            if not dev.enabled:
                continue
            session = self.device_manager.get_session(dev.id)
            if session.status == "online" and any(
                    ch.online and ch.channel_no not in dev.hidden_channels for ch in session.channels):
                return dev

    def _turn_preview_page(self, step):
        grid = self.video_grid
        if not 0 <= grid.current_page + step < grid.total_pages():
            neighbor = self._neighbor_device(step)
            if neighbor:
                self._activate_device(neighbor, last_page=step < 0)
                self._focus_device_item(neighbor.id)
                return
        if step > 0:
            grid.next_page()
        else:
            grid.prev_page()

    def _update_paging(self) -> None:
        # The device tree can also navigate directly to another page.
        if self._preview_page != self.video_grid.current_page:
            if self._rotation.isActive():
                self._rotation.start()
            self._preview_page = self.video_grid.current_page
            self._restore_stream_mode()
        has_pages = self.video_grid.total_pages() > 1 or self._neighbor_device(1) is not None
        self.prev_page_btn.setEnabled(has_pages)
        self.next_page_btn.setEnabled(has_pages)

    def eventFilter(self, watched, event):
        kind = event.type()
        if (kind in (QEvent.Type.Wheel, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and isinstance(watched, QWidget) and self.isFullScreen()
                and self.workspace_stack.currentIndex() == 0 and not self.video_grid.is_zoomed
                and (watched is self.video_grid or self.video_grid.isAncestorOf(watched))
                and (self.next_page_btn.isEnabled() or (kind != QEvent.Type.Wheel and self.patrol.mode))
                and not QApplication.activePopupWidget()
                and not QApplication.activeModalWidget()):
            if kind == QEvent.Type.Wheel:
                self._wheel_delta += event.angleDelta().y()
                if abs(self._wheel_delta) >= 120:
                    if self._wheel_delta > 0:
                        self._turn_preview_page(-1)
                    else:
                        self._turn_preview_page(1)
                    self._wheel_delta = 0
                    if self._rotation.isActive():
                        self._rotation.start()
                event.accept()
                return True
            if event.button() == Qt.MouseButton.MiddleButton:
                if kind == QEvent.Type.MouseButtonPress:
                    self.patrol.toggle()
                    QToolTip.showText(QCursor.pos(), f"每 {self.config.patrol_seconds} 秒轮巡" if self._rotation.isActive() else "已暂停轮巡", self)
                return True
        return super().eventFilter(watched, event)

    def _schedule_layout_save(self):
        if not self._closing and not self.isFullScreen():
            self._layout_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_layout_timer"):
            self._schedule_layout_save()

    def _save_layout(self):
        self._layout_timer.stop()
        self._layout_state.save(self, self._playback_panel)

    def _toggle_fullscreen(self) -> None:
        fullscreen = not self.isFullScreen()
        if fullscreen:
            self._save_layout()
            self._was_maximized = self.isMaximized()
        elif self._was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
        self.side_panel.setVisible(not fullscreen)
        self.statusBar().setVisible(not fullscreen)
        self.fullscreen_btn.setText("退出全屏" if fullscreen else "全屏")
        self.fullscreen_btn.setIcon(icon("fullscreen-exit" if fullscreen else "fullscreen"))
        if self._playback_panel is not None:
            self._playback_panel.set_fullscreen(fullscreen)
        self.live_toolbar.setVisible(not fullscreen)
        if fullscreen:
            # Clear the windowed minimum size before fitting the current screen.
            self.centralWidget().layout().activate()
            self.layout().activate()
            self.showFullScreen()
            QApplication.instance().installEventFilter(self)
            self._fullscreen_toolbar_timer.start()
        else:
            QApplication.instance().removeEventFilter(self)
            self.patrol.stop()
            self._wheel_delta = 0
            self._fullscreen_toolbar_timer.stop()

    def _update_fullscreen_toolbar(self) -> None:
        if not self.isFullScreen() or self.workspace_stack.currentIndex() != 0:
            return
        if self.views.combo.view().isVisible() or self.grid_combo.view().isVisible() or QApplication.activePopupWidget() is not None:
            return
        # Poll the cursor because the decoder HWND can receive mouse events directly.
        cursor = QCursor.pos()
        position = self.mapFromGlobal(cursor)
        at_top_edge = self.rect().contains(position) and position.y() < 6
        # Include the space between the screen edge and the toolbar.
        toolbar_bottom = self.live_toolbar.mapTo(self, self.live_toolbar.rect().bottomLeft()).y()
        over_toolbar = self.rect().contains(position) and position.y() <= toolbar_bottom
        keep_open = self.live_toolbar.isVisible() and over_toolbar
        self.live_toolbar.setVisible(self.isActiveWindow() and (at_top_edge or keep_open))

    def _on_escape(self) -> None:
        if self.workspace_stack.currentIndex() == 0:
            if self.video_grid.exit_zoom():
                return
        else:
            if self.playback_panel.exit_zoom():
                return
        if self.isFullScreen():
            self._toggle_fullscreen()

    def _append_log(self, level: str, msg: str) -> None:
        if self.logs is not None:
            actor = self.access.viewer
            self.logs.write(level, f"账号 ID={actor.id!r} · {msg}" if actor else msg)
        ts = datetime.now().strftime("%H:%M:%S")
        self._recent_logs.append(f"[{ts}] [{level}] {msg}")
        del self._recent_logs[:-12]
        text = msg if len(msg) <= 80 else f"{msg[:79]}…"
        self._latest_line = f"{level} · {text}"
        if level == "ERROR":
            self._log_refresh.stop()
            self._render_log()
        elif not self._log_refresh.isActive():
            self._log_refresh.start()

    def _render_log(self):
        self.log_label.setText(self._latest_line)
        self.log_label.setToolTip("\n".join(self._recent_logs))

    def _switch_tab(self, index: int, *, camera: tuple[str, int | None] | None = None) -> None:
        if index == 1 and not self.can_play:
            return
        if index == 1 and self._tree_refresh.isActive():
            self._rebuild_device_tree()
        if index == 1:
            # Device sessions keep changing while live preview is showing; refresh the
            # playback model on entry instead of on every live tree rebuild.
            self.playback_panel.refresh_devices(self.config.devices)
        if index != 0:
            self.patrol.stop()
        self.workspace_stack.setCurrentIndex(index)
        if self.isFullScreen():
            self.live_toolbar.hide()
        self.side_panel.setVisible(not self.isFullScreen())
        if self._playback_panel is not None:
            self._playback_panel.filter_pane.setVisible(index == 1)
        self.hint_lbl.setVisible(index == 0)
        if index == 1 and self.config.suspend_live_on_playback:
            self._suspend_for_playback()
        else:
            self.video_grid.set_preview_active(index == 0)
        if self._playback_panel is not None:
            self._playback_panel.set_active(index == 1, camera=camera)
        if index == 1 and camera is None:
            self._sync_playback_camera()

    def _playback_camera_from_item(self, item: QTreeWidgetItem | None) -> tuple[str, int | None] | None:
        meta = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not meta:
            return None
        if meta[0] in ("channel", "saved"):
            return meta[1], meta[2]
        if meta[0] == "device":
            return meta[1], None
        return None

    def _sync_playback_camera(self) -> None:
        camera = self._playback_camera_from_item(self.device_tree.currentItem())
        if camera is None and self._active_device_id is not None:
            camera = (self._active_device_id, None)
        if camera is not None:
            self.playback_panel.select_camera(*camera)

    def _select_channel_in_tree(self, device_id, channel_no):
        if not self.config.sync_channel_tree or self.workspace_stack.currentIndex() != 0:
            return
        item = self._channel_items.get((device_id, channel_no))
        if item is None or item.isHidden() or self.tree_search.text().strip():
            return
        with QSignalBlocker(self.device_tree):
            device = item.parent()
            if device.parent():
                device.parent().setExpanded(True)
                self.tree_state.changed(device.parent())
            device.setExpanded(True)
            self.tree_state.changed(device)
            self.tree_state.select(item)
            self.device_tree.setCurrentItem(item)
            self.device_tree.scrollToItem(item)

    def _select_idle_recorder(self, item, previous=None):
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
            return
        if self.workspace_stack.currentIndex() != 1 or self.playback_panel._playback_channels:
            return
        camera = self._playback_camera_from_item(item)
        if camera and camera[1] is None:
            self.playback_panel.select_camera(*camera)

    def _jump_to_playback(self, device_id: str, channel_no: int) -> None:
        self._switch_tab(1, camera=(device_id, channel_no))

    def _update_grid_choice(self) -> None:
        grid_choices(self.grid_combo, self.config.layouts, self.video_grid.grid_choice)

    def _update_stream_button(self) -> None:
        self.stream_pref_btn.setToolTip(
            f"临时选择对本次预览所有分页生效，切换设备或方案后恢复默认。右键可选自动码流（{self.config.auto_stream_grid} 画面及以上用子码流）。双击放大使用主码流。"
        )
        self.stream_pref_btn.setText(("主码流", "子码流", "自动码流")[self.video_grid.default_stream])

    def _stream_menu(self, pos) -> None:
        menu = QMenu(self)
        for mode, text in ((0, "主码流"), (1, "子码流"), (AUTO_STREAM, f"自动码流（{self.config.auto_stream_grid} 画面及以上用子码流）")):
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(mode == self.video_grid.default_stream)
            action.triggered.connect(lambda checked=False, value=mode: self._set_stream_mode(value))
        menu.addSeparator()
        menu.addAction("恢复默认设置", self._restore_stream_mode)
        menu.exec(self.stream_pref_btn.mapToGlobal(pos))

    def _remember_preference(self, **changes):
        if not self.can_manage:
            return
        for key, value in changes.items():
            self._previous_preferences.setdefault(key, getattr(self.config, key))
            setattr(self.config, key, value)
        self._preference_timer.start()

    def _flush_preferences(self):
        self._preference_timer.stop()
        if self.access.restricted:
            return
        previous, self._previous_preferences = self._previous_preferences, {}
        try:
            self.store.save(self.config)
        except OSError as exc:
            for key, value in previous.items():
                setattr(self.config, key, value)
            self._append_log("WARN", f"偏好保存失败：{exc}")
            self.statusBar().showMessage("分屏和方案偏好只在本次生效", 5000)

    def _commit_settings(self, **changes) -> bool:
        if not self.can_manage:
            return False
        candidate = replace(self.config, **changes)
        if {"views", "devices"} & changes.keys():
            candidate.viewers = changes["viewers"] = prune_grants(candidate.viewers, candidate.views, candidate.devices)
        if {"views", "favorites", "devices"} & changes.keys():
            available = {"device:" + d.id for d in candidate.devices} | {"group:favorites"}
            available.update("group:" + g.id for g in (*candidate.views, *candidate.favorites))
            route = tuple(k for k in candidate.patrol_targets if k in available)
            if route != candidate.patrol_targets:
                candidate.patrol_targets = changes["patrol_targets"] = route
        try:
            self.store.save(candidate)
            self._preference_timer.stop()
            self._previous_preferences.clear()
        except OSError as exc:
            QMessageBox.warning(self, "保存配置失败", str(exc))
            return False
        if "patrol_targets" in changes:
            self.patrol.stop()
        if {"viewers", "account_mode"} & changes.keys():
            before = {u.id: u for u in self.config.viewers}
            after = {u.id: u for u in candidate.viewers}
            affected = [uid for uid in before.keys() | after.keys() if before.get(uid) != after.get(uid)]
            self._append_log("INFO", f"管理员保存账号授权 · 变更账号 ID={affected}")
        for name, value in changes.items():
            setattr(self.config, name, value)
        if "devices" in changes:
            self.video_grid.memory.configure(self.config, edited=True)
            if isinstance(self.sdk, DeviceSDK):
                self.sdk.warm_preview(self.config.devices)
        return True

    def _on_grid_changed(self, size: int | Layout) -> None:
        if self.views.current:
            self.video_grid.set_grid_size(size)
            editable = self.views.current in self.config.views or not self.views.current.id
            if self.access.restricted or (self.can_manage and editable):
                self.views.dirty = True
                self.views.refresh_combo()
        else:
            self.video_grid.set_grid_size(size)
            if self.config.remember_grid and size != self.config.default_grid:
                changes = ({"default_layout": size.id} if isinstance(size, Layout)
                           else {"grid_size": size, "default_layout": ""})
                self._remember_preference(**changes)
        self._update_grid_choice()

    def _on_toggle_preview_stream(self) -> None:
        self._set_stream_mode(1 if self.video_grid.default_stream == 0 else 0)

    def _set_stream_mode(self, mode: int) -> None:
        self.video_grid.set_default_stream(mode, self.config.auto_stream_grid)
        self._update_stream_button()

    def _restore_stream_mode(self) -> None:
        item = self.views.current
        self._set_stream_mode(item.stream_type if item and item.stream_type != -1 else self.config.stream_type)

    def _stop_live_preview(self) -> None:
        self.patrol.stop()
        self._pending_location = None
        self.video_grid.stop_all()
        self._restore_stream_mode()

    def _focus_search(self):
        if self.side_panel.isVisible():
            self.tree_search.setFocus()
            self.tree_search.selectAll()

    def _filter_tree(self):
        query = self.tree_search.text().strip().casefold()
        tree = self.device_tree
        role = Qt.ItemDataRole.UserRole
        devices = {d.id: d for d in self.config.devices}
        matches = set()
        number = query.removeprefix("通道").strip()
        numeric = number.isdecimal() and len(number) <= 9

        def visit(node, inherited=False):
            meta = node.data(0, role)
            fields = [node.text(0)]
            if meta[0] in ("device", "channel", "saved"):
                dev = devices.get(meta[1])
                if dev:
                    fields.extend((dev.host, dev.display_name))
                fields.append(node.data(0, role + 1) or "")
            if numeric:
                matched = False
                if meta[0] in ("channel", "saved"):
                    source = self._channel_items.get((meta[1], meta[2]))
                    index = source.data(0, role + 2) if source else None
                    matched = int(number) in (index, meta[2])
            else:
                matched = inherited or any(query in field.casefold() for field in fields)
            visible = matched
            for i in range(node.childCount()):
                if visit(node.child(i), matched):
                    visible = True
            node.setHidden(not visible)
            if visible and query:
                if node.childCount():
                    node.setExpanded(True)
                if meta[0] in ("channel", "saved"):
                    matches.add(tuple(meta[1:3]))
            return visible

        with QSignalBlocker(tree):
            for i in range(tree.topLevelItemCount()):
                visit(tree.topLevelItem(i))
            if not query:
                self.tree_state.restore(tree.currentItem())
            tree.headerItem().setText(0, f"匹配 {len(matches)} 路" if query else "设备 / 通道")

    def _set_hidden_channels(self, dev, numbers):
        if not self._require_manage_password():
            return
        hidden = tuple(sorted(numbers))
        self._save_hidden({dev.id: hidden})

    def _save_hidden(self, changes):
        devices = [replace(d, hidden_channels=changes[d.id]) if d.id in changes else d
                   for d in self.config.devices]
        if not self._commit_settings(devices=devices):
            return False
        self._show_hidden.difference_update(changes)
        self._rebuild_device_tree()
        if self._auto_preview and not self.views.current and self._active_device_id in changes:
            self._refresh_preview()
        return True

    def _rebuild_device_tree(self) -> None:
        self._tree_refresh.stop()
        with QSignalBlocker(self.device_tree):
            self._populate_device_tree()

    def _manage_hidden_channels(self):
        from app.ui.hidden_channels import HiddenChannelsDialog
        if not self._require_manage_password():
            return
        dialog = HiddenChannelsDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def _restore_hidden(self, selected):
        changes = {}
        for dev in self.config.devices:
            remaining = tuple(n for n in dev.hidden_channels if (dev.id, n) not in selected)
            if remaining != dev.hidden_channels:
                changes[dev.id] = remaining
        return bool(changes) and self._save_hidden(changes)

    def _render_device(self, dev, group_item, current, receiving):
        keep_selected = None
        sess = self.device_manager.get_session(dev.id)
        status_map = {
            "offline": ("未连接", "#8b949e"),
            "connecting": ("连接中...", "#d29922"),
            "online": ("在线", "#3fb950"),
            "error": ("失败", "#f85149"),
        }
        st_text, st_color = status_map.get(sess.status, ("未知", "#8b949e"))
        if sess.status == "error" and self.device_manager.is_retrying(dev.id):
            st_text, st_color = "等待重连", "#d29922"
        if not dev.enabled:
            st_text, st_color = "已禁用", "#6e7681"


        suffix = f" ({dev.host})" if self.config.show_device_ip else ""
        camera = sess.is_camera(dev)
        compact = self.config.compact_cameras and sess.status == "online" and camera
        dev_item = self._device_nodes.get(dev.id)
        if dev_item is None:
            dev_item = self._device_nodes[dev.id] = QTreeWidgetItem(group_item)
        dev_item.setText(0, dev.display_name + suffix)
        dev_item.setText(1, st_text)
        dev_item.setToolTip(1, "")
        dev_item.setData(0, Qt.ItemDataRole.UserRole + 1, None)
        dev_item.setData(0, Qt.ItemDataRole.UserRole + 2, None)
        dev_item.setData(0, Qt.ItemDataRole.UserRole, ("device", dev.id))
        vendor = "大华" if dev.vendor == "dahua" else "海康"
        dev_item.setToolTip(0, f"{vendor} · {dev.host}:{dev.port}")
        dev_item.setForeground(1, QColor(status_color(st_color)))
        if sess.error_message:
            dev_item.setToolTip(0, sess.error_message)
            dev_item.setToolTip(1, sess.error_message)
        numbers = tuple(ch.channel_no for ch in dev.ordered_channels(sess.channels)
                        if ch.channel_no not in dev.hidden_channels or dev.id in self._show_hidden)
        signature = (compact, numbers)
        if self._node_shape.get(dev.id) != signature:
            for number in self._node_shape.get(dev.id, (False, ()))[1]:
                self._channel_items.pop((dev.id, number), None)
            dev_item.takeChildren()
            self._node_shape[dev.id] = signature
        if current == ("device", dev.id):
            keep_selected = dev_item

        for number in numbers:
            ch = sess.channel(number)
            hidden = ch.channel_no in dev.hidden_channels
            if hidden and dev.id not in self._show_hidden:
                continue
            channel_online = sess.status == "online" and ch.online
            key = (dev.id, sess.user_id, ch.channel_no)
            streaming = key in receiving
            reported = ch.status_known and not ch.stream_confirmed
            if reported or not channel_online or streaming:
                self._recent_streams.pop(key, None)
            recent = key in self._recent_streams and self._recent_streams[key] > monotonic()
            confirmed = ch.status_known or camera or streaming or recent
            ch_status = ("在线" if confirmed else "状态未知") if channel_online else "离线"
            label = ch.name
            color = status_color("#3fb950" if channel_online and confirmed else "#6e7681")
            if compact:
                ch_item = dev_item
                ch_item.setText(1, ch_status)
            else:
                ch_item = self._channel_items.get((dev.id, number))
                state = (sess.user_id, vendor, dev.host, dev.port, ch.name, ch.display_index,
                         ch.ip_address, ch_status, reported, hidden, streaming, recent, camera, color)
                if ch_item is not None and ch_item.render_state == state:
                    if current and current[:3] == ("channel", dev.id, number):
                        keep_selected = ch_item
                    continue
                if ch_item is None:
                    ch_item = QTreeWidgetItem(dev_item)
                ch_item.render_state = state
                ch_item.setText(0, label)
                ch_item.setText(1, ch_status)
                ch_item.setToolTip(1, "")
            if hidden:
                ch_item.setText(1, "已隐藏")
            ch_item.setData(0, Qt.ItemDataRole.UserRole + 2, ch.display_index)
            ch_item.setData(0, Qt.ItemDataRole.UserRole + 1,
                            f"{label} 通道{ch.display_index} 通道 {ch.display_index} {ch.channel_no} {ch.ip_address}")
            ch_item.setToolTip(0, f"{vendor} · {dev.host}:{dev.port} · 通道 {ch.display_index} · {label}")
            ch_item.setData(0, Qt.ItemDataRole.UserRole, ("channel", dev.id, ch.channel_no, label))
            if channel_online and not reported and not hidden:
                hint = "已收到预览数据" if streaming else ("摄像头已登录" if camera else "录像机未返回通道状态")
                if ch.stream_confirmed and not streaming:
                    hint = "最近一次后台检查已确认该通道收流"
                if recent and not streaming:
                    hint = "最近 60 秒内收到预览数据，录像机未确认状态"
                if not confirmed and dev.vendor == "dahua":
                    hint = "录像机未确认通道状态。可打开预览验证收流，或右键录像机重新扫描通道。"
                ch_item.setToolTip(1, hint)
                if streaming or recent:
                    diagnostics.trace("通道在线", session=sess.user_id, channel=number, source="实时收流" if streaming else "近期收流")
            ch_item.setForeground(1, QColor(color))
            self._channel_items[dev.id, ch.channel_no] = ch_item
            if current and current[:3] == ("channel", dev.id, ch.channel_no):
                keep_selected = ch_item

        if dev.vendor == "dahua" and diagnostics.enabled():
            self._trace_dahua_tree(dev, sess, dev_item)
        if dev.id == self._active_device_id:
            dev_item.setForeground(0, QColor(status_color("#79c0ff")))

        return keep_selected

    def _trace_dahua_tree(self, dev, sess, node):
        if sess.status != "online":
            return
        unknown, inferred = [], []
        hidden = 0
        for channel in sess.channels:
            item = self._channel_items.get((dev.id, channel.channel_no))
            if item is None or item.text(1) == "已隐藏":
                hidden += 1
            elif item.text(1) == "状态未知":
                unknown.append(channel.channel_no + 1)
            elif item.text(1) == "在线" and (not channel.status_known or channel.stream_confirmed):
                inferred.append(channel.channel_no + 1)
        snapshot = (sess.user_id, len(sess.channels), hidden, unknown, inferred)
        if getattr(node, "_debug_snapshot", None) != snapshot:
            node._debug_snapshot = snapshot
            diagnostics.trace("大华设备树状态", session=sess.user_id, recorder="在线",
                              total=len(sess.channels), hidden=hidden, numbering="界面从1开始",
                              unknown=unknown, inferred_online=inferred)
        if node.data(0, Qt.ItemDataRole.UserRole)[0] == "device":
            node.setToolTip(1, f"调试会话 {sess.user_id} · 状态未知 {len(unknown)} 路")

    def _remember_stream(self, key, intentional):
        device, user, number = key
        dev = self._device_index.get(device)
        if not dev or dev.vendor != "dahua":
            return
        session = self.device_manager.get_session(device)
        channel = session.channel(number)
        if (intentional and session.status == "online" and session.user_id == user and channel
                and channel.online and (not channel.status_known or channel.stream_confirmed)):
            self._recent_streams[key] = monotonic() + 60
            if not self._recent_timer.isActive():
                self._recent_timer.start()
        elif self._recent_streams.pop(key, None) is not None:
            self._dirty_devices.add(device)
            self._schedule_tree_refresh()

    def _expire_streams(self):
        for key, expiry in list(self._recent_streams.items()):
            if expiry <= monotonic():
                del self._recent_streams[key]
                if key[0] in self._device_nodes:
                    self._dirty_devices.add(key[0])
        if not self._recent_streams:
            self._recent_timer.stop()
        if self._dirty_devices:
            self._schedule_tree_refresh()

    def _suspend_for_playback(self):
        self.video_grid.suspend_live_streams()

    def _refresh_tree_nodes(self):
        dirty, self._dirty_devices = self._dirty_devices, set()
        receiving = self.video_grid.receiving_channels()
        dirty.update(row[0] for row in receiving ^ self._receiving)
        self._receiving = receiving
        if any(key not in self._device_nodes for key in dirty):
            self._rebuild_device_tree()
            return
        item = self.device_tree.currentItem()
        current = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        selected = None
        with QSignalBlocker(self.device_tree):
            for key in dirty:
                node = self._device_nodes[key]
                selected = self._render_device(self._device_index[key], node.parent(), current, receiving) or selected
                self.views.refresh_favorites(key)
            if selected and selected is not self.device_tree.currentItem():
                self.device_tree.setCurrentItem(selected)
            if self.tree_state.selected and not self.device_tree.currentItem():
                self.tree_state.restore(None)
            if self.tree_search.text().strip():
                self._filter_tree()
        if self.workspace_stack.currentIndex() == 1:
            self.playback_panel.refresh_devices(self.config.devices)
        self._update_tree_status(sum(self.device_manager.get_session(k).status == "online" for k in self._device_index))

    def _populate_device_tree(self):
        count = sum(len(dev.hidden_channels) for dev in self.config.devices)
        self.hidden_btn.setText(f"隐藏通道 ({count})")
        self.hidden_btn.setToolTip("查看所有设备的隐藏通道，支持批量恢复")
        item = self.device_tree.currentItem()
        current = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        self._dirty_devices.clear()
        self._device_index = {d.id: d for d in self.config.devices}
        self._indexed_devices = self.config.devices
        self._device_nodes = {}
        self._node_shape = {}
        self._channel_items = {}
        self.device_tree.clear()
        keep_selected = self.views.build_tree(self.device_tree, {}, current)
        groups: dict[str, QTreeWidgetItem] = {}

        online_devices = 0

        for group_name in self.config.group_names():
            group_item = QTreeWidgetItem([group_name, ""])
            group_item.setData(0, Qt.ItemDataRole.UserRole, ("group", group_name))
            self.device_tree.addTopLevelItem(group_item)
            groups[group_name] = group_item
            if current == ("group", group_name):
                keep_selected = group_item

        self._receiving = receiving = self.video_grid.receiving_channels()
        for dev in self.config.devices:
            group_item = groups[dev.group.strip() or self.config.default_group]

            keep_selected = self._render_device(dev, group_item, current, receiving) or keep_selected
            online_devices += int(self.device_manager.get_session(dev.id).status == "online")

        if self.workspace_stack.currentIndex() == 1:
            self.playback_panel.refresh_devices(self.config.devices)
        self.tree_state.restore(keep_selected)
        if self.tree_search.text().strip():
            self._filter_tree()
        self._update_tree_status(online_devices)

    def _update_tree_status(self, online_devices):
        current_device = self._find_device(self._active_device_id)
        current_text = f"当前设备 · {current_device.name}" if current_device else "未选择设备"
        if self.views.current:
            current_text = f"当前画面 · {self.views.current.name}"
        self.status_label.setText(
            f"{current_text}    已配置 {len(self.config.devices)} 台 · 在线 {online_devices} 台"
        )
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)

    def _schedule_tree_refresh(self):
        if not self._closing and not self._tree_refresh.isActive():
            self._tree_refresh.start()

    def _on_device_updated(self, device_id: str) -> None:
        if self._closing:
            return
        # Coalesce login bursts without delaying stream teardown or preview changes.
        self._dirty_devices.add(device_id)
        self._schedule_tree_refresh()
        if self.video_grid.total_pages() == 1:
            self._update_paging()
        if self.device_manager.get_session(device_id).status != "online":
            for key in tuple(self._recent_streams):
                if key[0] == device_id:
                    del self._recent_streams[key]
            self.video_grid.stop_device_streams(device_id)
        if self._auto_preview:
            if self.views.current:
                if self._view_source is not self.views.current:
                    self._refresh_preview()
                elif device_id in self._view_positions:
                    for index, ref in self._view_positions[device_id]:
                        self._view_playlist[index] = self.views.resolve(ref)
                    self.video_grid.set_playlist_and_play(self._view_playlist, reset_page=False)
            elif device_id == self._active_device_id:
                self._refresh_preview()

    def _selected_device_id(self) -> str | None:
        item = self.device_tree.currentItem()
        if item is None:
            return None
        meta = item.data(0, Qt.ItemDataRole.UserRole)
        if not meta:
            return None
        if meta[0] == "device":
            return meta[1]
        if meta[0] == "channel":
            return meta[1]
        return None

    def _find_device(self, dev_id: str | None) -> DeviceConfig | None:
        if (getattr(self, "_indexed_devices", None) is not self.config.devices
                or len(self._device_index) != len(self.config.devices)):
            self._device_index = {d.id: d for d in self.config.devices}
            self._indexed_devices = self.config.devices
        return self._device_index.get(dev_id)

    @property
    def can_manage(self):
        return self.access.level >= Level.ADMIN

    @property
    def can_play(self):
        return self.access.level >= Level.PLAYBACK

    @property
    def can_export(self):
        return self.access.level >= Level.EXPORT

    def _validate_session(self):
        if not self._closing and not self.store.session_current():
            self._session_timer.stop()
            self._append_log("WARN", f"配置已变更，账号 {self.access.viewer.id} 需重新登录")
            self._switch_login(confirmed=True)

    def _toggle_access(self):
        if self.access.elevated:
            self.access.lock()
        else:
            self._require_manage_password()

    def _require_manage_password(self) -> bool:
        if self.can_manage:
            return True
        if self.access.restricted:
            return False
        credential = self.access.viewer.password_hash if self.access.viewer else self.config.manage_password
        if not request_manage_password(self, credential):
            self._append_log("INFO", "未解锁管理员")
            return False
        self.access.set_admin(True)
        return True

    def _apply_access(self):
        from PySide6.QtWidgets import QDialog
        from app.ui.export_dialog import ExportDialog

        locked = self.access.level < 0
        if not self.can_manage:
            if self.isFullScreen() and locked:
                self._toggle_fullscreen()
            for menu in self.findChildren(QMenu):
                if menu.isVisible():
                    menu.close()
            for dialog in reversed(self.findChildren(QDialog)):
                if not dialog.isVisible():
                    continue
                if isinstance(dialog, ExportDialog):
                    if not self.can_export:
                        dialog.hide()
                elif self._playback_panel is not None and dialog is self._playback_panel.exports:
                    if not self.can_export:
                        dialog.hide()
                else:
                    dialog.reject()
            for window in self.findChildren(QMainWindow):
                if window.isVisible():
                    window.close()
            if not self.can_play and self.workspace_stack.currentIndex() == 1:
                self._switch_tab(0)
        if locked:
            self.patrol.stop()
            self.video_grid.mute_preview()
        self.centralWidget().setVisible(not locked)
        self.fullscreen_shortcut.setEnabled(not locked)
        self.lock_switch.setVisible(locked)
        self.lock_btn.setVisible(self.access.protected)
        self.lock_btn.setText("解锁管理员" if locked else (
            "锁定管理员" if self.access.elevated else LABELS[self.access.level] + " · 解锁"))
        if locked:
            self.statusBar().clearMessage()
        self.setWindowTitle(f"{self.app_title}  v{self.app_version}" + (" · 已锁定" if locked else ""))
        self.status_label.setVisible(not locked)
        self.log_label.setVisible(self.can_manage)
        for widget in (self.add_dev_btn, self.group_btn, self.import_dev_btn, self.export_dev_btn,
                       self.hidden_btn):
            widget.setVisible(self.can_manage)
        self.security_btn.setVisible(not self.access.restricted)
        self.security_btn.setText("管理设置" if not self.can_manage else "")
        self.security_btn.setFixedWidth(34 if self.can_manage else 110)
        self.hint_lbl.setText(("按住 Ctrl 单击多选设备，拖到分组名称即可移组。" if self.can_manage else "")
                              + "双击通道查看，双击视频放大或还原。")
        self.views.set_access()
        self.patrol.settings_action.setVisible(self.can_manage)
        self.download_button.setVisible(self.can_export)
        self.video_grid.set_access(self.access.level)
        if self._playback_panel is not None:
            self._playback_panel.set_access(self.access.level)
        if self.access.restricted:
            self.switch_login_btn.setText(LABELS[self.access.level] + " · 切换登录")
        if self.access.protected:
            self._append_log("INFO", "访问权限 · " + ("已锁定" if locked else LABELS[self.access.level]))

    def _on_security_settings(self, *, show_login: bool = False, section=None) -> None:
        if self.access.restricted:
            return
        if not self._require_manage_password():
            return
        if section in ("layouts", "views", "favorites") and self.views.dirty:
            if not self.views.can_leave():
                return
            # A discarded draft should not remain on screen marked as saved.
            saved = self.config.collection(self.views.current.id) if self.views.current.id else None
            if saved:
                self.views.open(saved, remember=False)
            else:
                self.views.leave()
        updated = replace(self.config)
        dialog = SecurityDialog(updated, self, store=self.store)
        dialog.before_import = self._confirm_session_change
        if section in ("layouts", "views", "favorites"):
            dialog.setWindowTitle("画面管理")
            dialog.tabs.hide()
            dialog.picture_tabs.show()
        if section == "layouts":
            dialog.picture_tabs.setCurrentWidget(dialog.layout_page)
            current = self.video_grid.custom_layout
            if current in dialog.layout_page.items:
                dialog.layout_page.list.setCurrentRow(dialog.layout_page.items.index(current))
        elif section in ("views", "favorites"):
            dialog.picture_tabs.setCurrentWidget(dialog._lists[section].parentWidget())
        elif section == "preview":
            dialog.tabs.setCurrentWidget(dialog.preview_page)
        elif section == "tree":
            dialog.tabs.setCurrentWidget(dialog.tree_panel)
        if show_login:
            dialog.tabs.setCurrentWidget(dialog.admin_page)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            if dialog.config_imported:
                self._preference_timer.stop()
                self._switch_login(confirmed=True)
                return
            changes = {field.name: getattr(updated, field.name) for field in fields(updated)
                       if getattr(updated, field.name) != getattr(self.config, field.name)}
            reset = updated.detect_streams and dialog.redetect.isChecked()
            if changes and not self._commit_settings(**changes):
                return
            enabled = dialog.autostart_box.isChecked()
            if enabled != dialog.autostart_initial:
                try:
                    autostart.set_enabled(enabled)
                except OSError as exc:
                    QMessageBox.warning(self, "开机启动设置失败", str(exc))
                else:
                    self._append_log("INFO", "已启用开机启动" if enabled else "已关闭开机启动")
            if not changes and not reset:
                return
            if "theme" in changes:
                apply_theme(updated.theme)
            if {"theme", "tree_mode", "remember_selection", "compact_cameras", "show_device_ip",
                "expand_new_groups", "expand_new_recorders"} & changes.keys():
                if "tree_mode" in changes or "remember_selection" in changes:
                    self.tree_state.reset()
                self._rebuild_device_tree()
            if self.logs is not None:
                # Activate tracing before existing preview and playback surfaces are refitted.
                diagnostics.configure(self.logs, self.config.debug_mode)
            self.video_grid.configure_streams(updated, self.device_manager, reset=reset)
            if reset:
                self._append_log("INFO", "已清除本机码流记录，正在重新检测在线录像机")
            elif ((updated.detect_streams and "detect_streams" in changes)
                  or (updated.aspect_mode in ("original", "encoded") and "aspect_mode" in changes)):
                self.device_manager.detect_again()
            self.video_grid.set_preview_mode(updated.preview_mode)
            if isinstance(self.sdk, DeviceSDK):
                self.sdk.configure_video(updated.preview_buffer, updated.hardware_decode)
            if "capture_dir" in changes:
                self.video_grid.set_capture_dir(Path(updated.capture_dir))
            if (panel := self._playback_panel) is not None:
                panel.download_workers = updated.download_workers
                panel.exports.set_limit(updated.download_workers)
                panel.split_minutes = updated.split_minutes
                panel.aspect_mode = updated.aspect_mode
                panel.fit_surfaces()
                if "export_dir" in changes:
                    panel.export_dir = Path(updated.export_dir)
                    panel.export_btn.setToolTip(f"保存位置：{updated.export_dir}")
                if "capture_dir" in changes:
                    panel.capture_dir = Path(updated.capture_dir)
            if {"views", "favorites"} & changes.keys():
                self.views.reload()
            if {"grid_size", "layouts", "default_layout"} & changes.keys():
                if not self.views.current:
                    if self.video_grid.grid_choice != updated.default_grid:
                        self.video_grid.set_grid_size(updated.default_grid)
                elif self.video_grid.custom_layout:
                    current = self.video_grid.custom_layout
                    spec = updated.layout_by_id(current.id)
                    if spec != current:
                        if spec and self.views.dirty:
                            self.views.current = self.views.snapshot().with_layout(spec)
                        self.video_grid.set_grid_size(spec or updated.default_grid)
                        self._refresh_preview()
                self._update_grid_choice()
            if updated.suspend_live_on_playback and self.workspace_stack.currentIndex() == 1:
                self._suspend_for_playback()
            if "stream_type" in changes:
                self._restore_stream_mode()
            elif "auto_stream_grid" in changes:
                self._set_stream_mode(self.video_grid.default_stream)
            if self.logs is not None:
                self.logs.set_retention(self.config.log_retention_days)
                if "debug_mode" in changes:
                    for dev in self.config.devices:
                        node = self._device_nodes.get(dev.id)
                        if dev.vendor == "dahua" and node is not None:
                            node._debug_snapshot = None
                            if diagnostics.enabled():
                                self._trace_dahua_tree(dev, self.device_manager.get_session(dev.id), node)
                            elif node.toolTip(1).startswith("调试会话"):
                                node.setToolTip(1, "")
            if self.access.viewer and self.access.viewer not in updated.viewers:
                self._switch_login(confirmed=True)
                return
            self.access.configure(updated, bool(updated.manage_password))
            self.switch_login_btn.setVisible(updated.account_mode)
            self._append_log("INFO", "软件设置已更新")

    def _downloads_active(self):
        return self._playback_panel is not None and self._playback_panel.exports.has_active_tasks()

    def _confirm_session_change(self):
        if not self.views.can_leave(defer_discard=True):
            return False
        if self._downloads_active() and QMessageBox.question(
            self, "切换登录", "切换登录将中断未完成的录像导出任务，是否继续？",
            defaultButton=QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return False
        return True

    def _switch_login(self, *, confirmed=False) -> None:
        if not confirmed and not self._confirm_session_change():
            return
        self.switch_login = True
        self._append_log("INFO", "结束当前会话，切换登录")
        self.close()

    def _on_add_group(self) -> None:
        if not self._require_manage_password():
            return
        name, accepted = QInputDialog.getText(self, "新建分组", "分组名称")
        name = name.strip()
        if accepted and name:
            if name not in self.config.group_names():
                if not self._commit_settings(groups=[*self.config.groups, name]):
                    return
                self._rebuild_device_tree()
            self._select_group(name)

    def _select_group(self, name: str) -> None:
        for index in range(self.device_tree.topLevelItemCount()):
            item = self.device_tree.topLevelItem(index)
            if item.text(0) == name:
                self.device_tree.setCurrentItem(item)
                break

    def _focus_device_item(self, device_id: str) -> None:
        for index in range(self.device_tree.topLevelItemCount()):
            group_item = self.device_tree.topLevelItem(index)
            for child_index in range(group_item.childCount()):
                child = group_item.child(child_index)
                meta = child.data(0, Qt.ItemDataRole.UserRole)
                if meta and meta[0] in ("device", "channel") and meta[1] == device_id:
                    group_item.setExpanded(True)
                    if self.workspace_stack.currentIndex() == 0:
                        self.device_tree.setCurrentItem(child)
                    self.device_tree.scrollToItem(child)
                    return

    def _selected_group(self) -> str | None:
        item = self.device_tree.currentItem()
        role = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        return role[1] if role and role[0] == "group" else None

    def _add_group_actions(self, menu: QMenu) -> None:
        rename = menu.addAction(icon("edit"), "重命名分组", self._on_rename_group)
        up = menu.addAction(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowUp), "上移分组", lambda: self._move_group(-1))
        down = menu.addAction(self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowDown), "下移分组", lambda: self._move_group(1))
        delete = menu.addAction(icon("delete"), "删除选中分组", self._on_delete_selected_group)

        def update_actions() -> None:
            names = self.config.group_names()
            group = self._selected_group()
            index = names.index(group) if group in names else -1
            rename.setEnabled(index >= 0)
            up.setEnabled(index > 0)
            down.setEnabled(0 <= index < len(names) - 1)
            delete.setEnabled(index >= 0 and group != self.config.default_group)

        menu.aboutToShow.connect(update_actions)

    def _on_rename_group(self) -> None:
        group = self._selected_group()
        if group is None:
            return
        if not self._require_manage_password():
            return
        name, accepted = QInputDialog.getText(self, "重命名分组", "分组名称", text=group)
        name = name.strip()
        if not accepted or name == group:
            return
        names = self.config.group_names()
        if not name or name in names:
            QMessageBox.warning(self, "重命名分组", "请输入一个未使用的分组名称。")
            return
        names[names.index(group)] = name
        default = name if self.config.default_group == group else self.config.default_group
        members = [dev for dev in self.config.devices if dev.group.strip() == group]
        draft = replace(
            self.config, groups=names, default_group=default,
            devices=[replace(dev, group=name) if dev.group.strip() == group else dev for dev in self.config.devices],
        )
        if self._save_group_config(draft):
            self.config.groups = names
            self.config.default_group = default
            for dev in members:
                dev.group = name
            self._rebuild_device_tree()
            self._select_group(name)

    def _move_group(self, offset: int) -> None:
        group = self._selected_group()
        names = self.config.group_names()
        if group not in names:
            return
        if not self._require_manage_password():
            return
        index = names.index(group)
        target = index + offset
        if not 0 <= target < len(names):
            return
        names[index], names[target] = names[target], names[index]
        if self._save_group_config(replace(self.config, groups=names)):
            self.config.groups = names
            self._rebuild_device_tree()

    def _save_group_config(self, config: AppConfig) -> bool:
        try:
            self.store.save(config)
        except OSError as exc:
            QMessageBox.warning(self, "分组管理", f"无法保存分组配置。\n{exc}")
            return False
        return True

    def _on_delete_selected_group(self) -> None:
        group = self._selected_group()
        default = self.config.default_group
        if not group or group == default:
            return
        if not self._require_manage_password():
            return
        members = [dev for dev in self.config.devices if dev.group.strip() == group]
        message = f"确定删除分组「{group}」？"
        if members:
            message += f"\n其中 {len(members)} 台设备将移到「{default}」。"
        if QMessageBox.question(self, "删除分组", message) != QMessageBox.StandardButton.Yes:
            return
        updated = replace(self.config,
                          devices=[replace(dev, group=default) if dev in members else dev for dev in self.config.devices],
                          groups=[name for name in self.config.groups if name != group])
        if not self._save_group_config(updated):
            return
        for dev in members:
            dev.group = default
        self.config.groups = updated.groups
        self._rebuild_device_tree()

    def _device_target_group(self) -> str:
        current = self.device_tree.currentItem()
        group = self.config.default_group
        while current is not None:
            meta = current.data(0, Qt.ItemDataRole.UserRole)
            if meta and meta[0] == "group":
                group = meta[1]
                break
            current = current.parent()
        return group

    def _move_devices_to_group(self, ids, group):
        selected = set(ids)
        groups = self.config.group_names()
        if group not in groups or not any(
                d.id in selected and (d.group.strip() or self.config.default_group) != group
                for d in self.config.devices):
            return
        if not self._require_manage_password():
            return
        devices = [replace(d, group=group) if d.id in selected else d for d in self.config.devices]
        if not self._save_group_config(replace(self.config, devices=devices, groups=groups)):
            return
        self.config.groups = groups
        for device in self.config.devices:
            if device.id in selected:
                device.group = group
        self._rebuild_device_tree()
        tree = self.device_tree
        with QSignalBlocker(tree):
            tree.clearSelection()
            for key in ids:
                node = self._device_nodes.get(key)
                if node is not None:
                    node.setSelected(True)
        first = self._device_nodes.get(ids[0])
        if first is not None:
            first.parent().setExpanded(True)
            tree.scrollToItem(first)

    def _on_export_devices(self) -> None:
        if not self._require_manage_password():
            return
        from PySide6.QtCore import QIODevice, QSaveFile
        from PySide6.QtWidgets import QFileDialog
        from app.device_import import template_bytes

        devices = tuple(self.config.devices)
        if not devices:
            QMessageBox.information(self, "导出设备", "当前没有可导出的设备。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出设备（不含密码和码流解密密钥）", "QuickReplay-Devices.xlsx", "Excel 工作簿 (*.xlsx)")
        if not path:
            return
        try:
            content = template_bytes(devices)
            target = QSaveFile(path)
            if (not target.open(QIODevice.OpenModeFlag.WriteOnly)
                    or target.write(content) != len(content) or not target.commit()):
                raise OSError(target.errorString())
        except Exception:
            QMessageBox.warning(self, "导出设备失败", "无法生成或保存 Excel，请检查设备资料、保存位置及文件占用情况。")
            return
        QMessageBox.information(self, "导出设备", f"已导出 {len(devices)} 台设备，不含密码和码流解密密钥。\n"
                                "如需迁移密码和密钥，请使用配置导出和导入。")

    def _on_import_devices(self) -> None:
        if not self._require_manage_password():
            return
        from app.ui.device_import_dialog import DeviceImportDialog

        dialog = DeviceImportDialog(tuple(self.config.devices), self._device_target_group(), self)
        try:
            if not dialog.exec() or not dialog.devices:
                return
            added = dialog.devices
            devices = [*self.config.devices, *added]
            groups = replace(self.config, devices=devices).group_names()
            if not self._commit_settings(devices=devices, groups=groups):
                return
            self._rebuild_device_tree()
            self._focus_device_item(added[0].id)
            message = f"已导入 {len(added)} 台设备，双击设备可连接预览。"
            self._append_log("INFO", message)
            self.statusBar().showMessage(message, 8000)
        finally:
            dialog.deleteLater()

    def _on_add_device(self) -> None:
        if not self._require_manage_password():
            return
        group = self._device_target_group()
        dlg = DeviceDialog(
            self.device_manager, parent=self, groups=self.config.group_names(), selected_group=group,
            default_group=self.config.default_group, existing_devices=tuple(self.config.devices),
        )
        accepted = dlg.exec()
        dlg.deleteLater()
        if accepted:
            dev = dlg.build_config()
            devices = [*self.config.devices, dev]
            if not self._commit_settings(devices=devices, groups=replace(self.config, devices=devices).group_names()):
                return
            self._rebuild_device_tree()
            self._focus_device_item(dev.id)
            self._append_log("INFO", f"已添加设备：{dev.name} ({dev.host}:{dev.port})")
            self.device_manager.connect_device(dev)

    def _on_edit_selected_device(self) -> None:
        dev_id = self._selected_device_id()
        if not dev_id:
            QMessageBox.information(self, "提示", "请先在左侧列表选择一个设备。")
            return
        dev = self._find_device(dev_id)
        if dev is None:
            return
        if not self._require_manage_password():
            return
        dlg = DeviceDialog(
            self.device_manager, device=dev, parent=self, groups=self.config.group_names(),
            default_group=self.config.default_group, existing_devices=tuple(self.config.devices),
        )
        accepted = dlg.exec()
        dlg.deleteLater()
        if accepted:
            updated = dlg.build_config()
            was_connected = self.device_manager.is_requested(dev_id)
            if (
                (updated.host, updated.port, updated.vendor) != (dev.host, dev.port, dev.vendor)
                and any(key == dev_id for user in self.config.viewers for key, _ in user.channels)
            ):
                QMessageBox.warning(self, "设备已授权", "请先移除账号对此设备的通道授权，再修改地址、端口或品牌。")
                return
            devices = [updated if item.id == dev_id else item for item in self.config.devices]
            if not self._commit_settings(devices=devices, groups=self.config.group_names()):
                return
            connection_fields = ("host", "port", "vendor", "username", "password", "stream_key", "enabled")
            if all(getattr(updated, field) == getattr(dev, field) for field in connection_fields):
                self.device_manager.update_metadata(updated)
                if updated.name != dev.name:
                    self.video_grid.rename_device(dev_id, updated.name)
                self._rebuild_device_tree()
                return
            self.video_grid.memory.forget_device(dev_id)
            self.video_grid.stop_device_streams(dev_id)
            self.device_manager.disconnect_device(dev_id)
            self._rebuild_device_tree()
            if updated.enabled and (was_connected or dev_id == self._active_device_id or not dev.enabled):
                self.device_manager.connect_device(updated)

    def _on_order_devices(self) -> None:
        if len(self.config.devices) < 2:
            QMessageBox.information(self, "录像机排序", "添加至少两台设备后即可调整顺序。")
            return
        if not self._require_manage_password():
            return
        from app.ui.device_order_dialog import DeviceOrderDialog
        dialog = DeviceOrderDialog(self.config.devices, self._selected_device_id(), self)
        accepted = dialog.exec()
        devices = dialog.ordered_devices()
        dialog.deleteLater()
        if not accepted or devices == self.config.devices:
            return
        updated = replace(self.config, devices=devices, groups=self.config.group_names())
        try:
            self.store.save(updated)
        except OSError as exc:
            QMessageBox.warning(self, "保存录像机顺序失败", str(exc))
            return
        self.config.devices = updated.devices
        self.config.groups = updated.groups
        self._rebuild_device_tree()
        self._append_log("INFO", "已保存录像机顺序")

    def _on_order_channels(self, device: DeviceConfig) -> None:
        session = self.device_manager.get_session(device.id)
        if session.status != "online" or not session.channels or not self._require_manage_password():
            return
        from app.ui.channel_order_dialog import ChannelOrderDialog
        dialog = ChannelOrderDialog(device, session.channels, self)
        accepted = dialog.exec()
        order = dialog.channel_order()
        dialog.deleteLater()
        if not accepted or order == device.channel_order:
            return
        devices = [replace(item, channel_order=order) if item.id == device.id else item for item in self.config.devices]
        try:
            self.store.save(replace(self.config, devices=devices))
        except OSError as exc:
            QMessageBox.warning(self, "保存通道顺序失败", str(exc))
            return
        device.channel_order = order
        self._rebuild_device_tree()
        if device.id == self._active_device_id and self._auto_preview:
            self.video_grid.exit_zoom()
            self._refresh_preview(reset_page=True)
        self._append_log("INFO", f"已保存实时通道顺序：{device.name}")

    def _on_delete_selected_device(self) -> None:
        dev_id = self._selected_device_id()
        if not dev_id:
            QMessageBox.information(self, "提示", "请先在左侧列表选择一个设备。")
            return
        dev = self._find_device(dev_id)
        if dev is None:
            return
        if not self._require_manage_password():
            return
        linked = [v.name for v in [*self.config.views, *self.config.favorites]
                  if any(c.device_id == dev_id for c in v.channels)]
        if self.views.dirty and any(c.device_id == dev_id for c in self.views.current.channels):
            linked.append("未保存的画面方案")
        if linked:
            QMessageBox.warning(self, "设备正在使用", "请先在画面方案或收藏组移除该设备的通道：\n" + "、".join(linked))
            return
        reply = QMessageBox.question(
            self,
            "确认删除",
            f"确定要删除设备「{dev.name} ({dev.host})」吗？",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        devices = [d for d in self.config.devices if d.id != dev_id]
        if not self._commit_settings(devices=devices, groups=self.config.group_names()):
            return
        self.video_grid.stop_device_streams(dev_id)
        self.device_manager.disconnect_device(dev_id)
        if self._active_device_id == dev_id:
            self._active_device_id = None
            self._stop_live_preview()
        self._rebuild_device_tree()
        self._append_log("INFO", f"已删除设备：{dev.name}")

    def _on_connect_all(self) -> None:
        if self.workspace_stack.currentIndex() == 1:
            self.playback_panel.connect_device()
            return
        device = self._find_device(self._selected_device_id() or self._active_device_id)
        if device is None:
            self._connect_initial_recorder()
        else:
            self._activate_device(device)

    def _connect_on_start(self) -> None:
        if self._closing or not self._auto_preview or self.workspace_stack.currentIndex() != 0:
            return
        mode = self.config.startup_connect_mode()
        item = self.views.personal or self.config.collection(self.config.last_view if mode == "last" else mode)
        if item:
            self.views.open(item, remember=False)
            return
        if mode == "none":
            return
        self._connect_initial_recorder()
        if mode == "all":
            self.device_manager.connect_all(self.config.devices)

    def _connect_initial_recorder(self) -> None:
        if self._active_device_id is None and self.workspace_stack.currentIndex() == 0:
            device = next((dev for dev in self.config.devices if dev.enabled), None)
            if device:
                self._activate_device(device)

    def _activate_device(self, device: DeviceConfig, *, location=None, last_page=False) -> None:
        if not device.enabled:
            self._append_log("WARN", f"设备「{device.name}」已禁用。")
            return
        if not self.views.can_leave():
            return
        self.patrol.stop()
        self.views.leave()
        changed = self._active_device_id != device.id
        self._active_device_id = device.id
        self._auto_preview = True
        self._switch_tab(0)
        if changed:
            self._stop_live_preview()
            self.video_grid.stats.activation = (device.id, monotonic())
            self._append_log("INFO", f"正在切换录像机：{device.name}")
        self._pending_location = location
        self.device_manager.connect_device(device)
        self._refresh_preview(reset_page=changed and location is None, last_page=last_page)
        if device.id not in self._device_nodes:
            self._rebuild_device_tree()
        else:
            for key, node in self._device_nodes.items():
                if key == device.id:
                    node.setForeground(0, QColor(status_color("#79c0ff")))
                elif node.data(0, Qt.ItemDataRole.ForegroundRole) is not None:
                    node.setData(0, Qt.ItemDataRole.ForegroundRole, None)
            self._dirty_devices.add(device.id)
            self._schedule_tree_refresh()

    def _on_disconnect_current(self) -> None:
        if self._active_device_id is not None:
            self._auto_preview = False
            device_id, self._active_device_id = self._active_device_id, None
            self._stop_live_preview()
            self.device_manager.disconnect_device(device_id)

    def _on_disconnect_all(self) -> None:
        self._active_device_id = None
        self._pending_location = None
        self._auto_preview = False
        self._stop_live_preview()
        if self._playback_panel is not None:
            self._playback_panel.stop_by_user()
        self.device_manager.disconnect_all()
        self._rebuild_device_tree()

    def _build_playlist(self) -> list[tuple[str, str, int, int, str]]:
        if self.views.current:
            self._view_source = self.views.current
            self._view_positions = {}
            self._view_playlist = []
            for i, ref in enumerate(self.views.current.positions):
                if ref:
                    self._view_positions.setdefault(ref.device_id, []).append((i, ref))
                self._view_playlist.append(self.views.resolve(ref))
            return self._view_playlist
        self._view_source = None
        dev = self._find_device(self._active_device_id)
        if dev is None or not dev.enabled:
            return []
        sess = self.device_manager.get_session(dev.id)
        user_id = sess.user_id if sess.status == "online" else -1
        return [
            (dev.id, dev.name, user_id if ch.online else -1, ch.channel_no, ch.name)
            for ch in dev.ordered_channels(sess.channels) if ch.channel_no not in dev.hidden_channels
        ]

    def _refresh_preview(self, *, reset_page: bool = False, last_page=False) -> None:
        playlist = self._build_playlist()
        if self._pending_location and not self.views.current:
            ref, zoom = self._pending_location
            if ref.device_id == self._active_device_id:
                session = self.device_manager.get_session(ref.device_id)
                if session.status != "online" or not playlist:
                    self.statusBar().showMessage(f"等待录像机连接 · {ref.label}", 3000)
                    return
                self._pending_location = None
                if self.views.locate(ref, zoom, playlist):
                    return
                self.statusBar().showMessage(f"录像机中未找到通道 · {ref.label}", 4000)
            self._pending_location = None
        self.video_grid.set_playlist_and_play(playlist, reset_page=reset_page, last_page=last_page)

    def _on_preview_all(self) -> None:
        if self.views.current:
            self._auto_preview = True
            self.views.connect(self.views.current)
            self._refresh_preview(reset_page=True)
            return
        dev = self._find_device(self._active_device_id)
        if dev is None or not self.device_manager.is_requested(dev.id):
            QMessageBox.information(self, "提示", "当前没有可预览的在线通道，请先连接设备。")
            return
        self._switch_tab(0)
        self._auto_preview = True
        self._pending_location = None
        self._refresh_preview(reset_page=True)
        self._append_log("INFO", "已开启当前设备的分页预览")

    def _on_stop_all_preview(self) -> None:
        self._auto_preview = False
        self._stop_live_preview()
        self._append_log("INFO", "已停止全部实时预览")

    def _on_tree_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        meta = item.data(0, Qt.ItemDataRole.UserRole)
        if not meta:
            return
        if meta[0] == "favorite":
            item = self.config.collection(meta[1])
            if self.workspace_stack.currentIndex() == 1:
                self.views.playback(item)
            else:
                self.views.open(item)
            return
        if meta[0] in ("saved", "channel"):
            ref = WallChannel(*meta[1:4])
            if self.workspace_stack.currentIndex() == 1:
                if meta[0] == "saved":
                    self.views.playback(WallLayout("", "", "", (ref,)))
                else:
                    self.playback_panel.select_device_channel(ref.device_id, ref.channel_no)
            else:
                self.views.navigate(ref)
            return
        if meta[0] == "device":
            dev = self._find_device(meta[1])
            if dev is None:
                return
            if self.workspace_stack.currentIndex() == 1:
                self.playback_panel.select_camera(dev.id)
                if self.device_manager.get_session(dev.id).status in ("offline", "error"):
                    self.device_manager.connect_device(dev)
                self.playback_panel.choose_channels()
                return
            self._activate_device(dev)
            return

    def _open_ptz(self, device_id: str, channel_no: int) -> None:
        if not self.can_manage:
            return
        device = self._find_device(device_id)
        session = self.device_manager.get_session(device_id)
        channel = next((ch for ch in session.channels if ch.channel_no == channel_no and ch.online), None)
        if device is None or session.status != "online" or channel is None:
            return
        from app.ui.ptz_dialog import PtzDialog
        dialog = PtzDialog(self.sdk, session.user_id, channel_no, channel.name, self)
        dialog.log_emitted.connect(self._append_log)
        dialog.exec()
        dialog.deleteLater()

    def _open_device_time(self, device: DeviceConfig) -> None:
        if not self._require_manage_password():
            return
        if self.device_manager.get_session(device.id).status != "online":
            QMessageBox.information(self, "同步时间", "请先连接该设备。")
            return
        dialog = DeviceTimeDialog(self.device_manager, device, self)
        dialog.exec()
        dialog.deleteLater()

    def _on_tree_context_menu(self, pos) -> None:
        item = self.device_tree.itemAt(pos)
        if item is None:
            menu = QMenu(self)
            connect_action = menu.addAction(icon("link"), "连接首台启用设备", self._connect_initial_recorder)
            connect_action.setEnabled(self.workspace_stack.currentIndex() == 0 and any(dev.enabled for dev in self.config.devices))
            if not self.can_manage:
                menu.exec(self.device_tree.viewport().mapToGlobal(pos))
                return
            menu.addAction(icon("disconnect"), "断开全部设备", self._on_disconnect_all)
            menu.addSeparator()
            menu.addAction(icon("ordered-list"), "录像机排序…", self._on_order_devices)
            menu.addAction("隐藏通道…", self._manage_hidden_channels)
            menu.addAction("预览与回放设置…", lambda: self._on_security_settings(section="preview"))
            menu.addAction("设备列表显示…", lambda: self._on_security_settings(section="tree"))
            menu.addAction(icon("lock"), "软件设置", self._on_security_settings)
            menu.exec(self.device_tree.viewport().mapToGlobal(pos))
            return
        meta = item.data(0, Qt.ItemDataRole.UserRole)
        if not meta:
            return

        menu = QMenu(self)
        menu.aboutToHide.connect(menu.deleteLater)
        self.device_tree.setCurrentItem(item)
        if self.workspace_stack.currentIndex() == 1 and meta[0] in ("channel", "saved"):
            ref = (meta[1], meta[2])
            panel = self.playback_panel
            refs = panel._playback_channels
            menu.addAction("单独回放", lambda: self.views.playback(
                WallLayout("", "", "", (WallChannel(*meta[1:4]),))))
            if ref in refs:
                menu.addAction("从当前回放移除", lambda: panel.edit_group(ref, remove=True))
            elif panel._key_for(ref):
                add = menu.addAction("添加到当前回放", lambda: panel.edit_group(ref))
                add.setEnabled(len(refs) < panel.MAX_CHANNELS)
                if refs:
                    replace_menu = menu.addMenu("替换回放画面")
                    for index, (target, label, *_) in enumerate(panel._camera_entries(), 1):
                        replace_menu.addAction(f"{index} · {label}",
                            lambda checked=False, key=target: panel.edit_group(ref, key))
            else:
                menu.addAction("连接设备", lambda: self.device_manager.connect_device(self._find_device(ref[0])))
            menu.exec(self.device_tree.viewport().mapToGlobal(pos))
            return
        if meta[0] in ("favorite", "saved"):
            self.views.tree_menu(menu, meta)
            menu.exec(self.device_tree.viewport().mapToGlobal(pos))
        elif meta[0] == "group":
            if not self.can_manage:
                return
            menu.addAction(icon("plus"), "向此分组添加设备", self._on_add_device)
            menu.addAction("导入到此分组…", self._on_import_devices)
            menu.addAction(icon("folder-add"), "新建分组", self._on_add_group)
            self._add_group_actions(menu)
            menu.exec(self.device_tree.viewport().mapToGlobal(pos))
        elif meta[0] == "device":
            dev_id = meta[1]
            dev = self._find_device(dev_id)
            if dev is None:
                return
            sess = self.device_manager.get_session(dev_id)
            dispatch = self._device_menu(menu, dev, sess)
            dispatch(menu.exec(self.device_tree.viewport().mapToGlobal(pos)))
        elif meta[0] == "channel":
            _, dev_id, ch_no, ch_name = meta
            dev = self._find_device(dev_id)
            sess = self.device_manager.get_session(dev_id)
            if dev is None or sess.status != "online":
                return
            self.views.navigation_menu(menu, WallChannel(dev_id, ch_no, ch_name))
            act_pb = menu.addAction(icon("play-circle"), "录像回放与导出")
            self.views.favorite_menu(menu, WallChannel(dev_id, ch_no, ch_name))
            hidden = ch_no in dev.hidden_channels
            act_hide = menu.addAction("恢复显示此通道" if hidden else "从本机实时列表隐藏（不改变权限）")
            act_hide.setToolTip("仅影响本机设备树和普通分页预览，收藏、方案、回放保留")
            rename_user = sess.user_id
            act_rename = menu.addAction(icon("edit"), "编辑通道名称")
            act_ptz = menu.addAction(icon("control"), "云台控制")
            act_pb.setVisible(self.can_play)
            act_pb.setText("录像回放与导出" if self.can_export else "录像回放")
            for action in (act_hide, act_rename, act_ptz):
                action.setVisible(self.can_manage)
            act_ptz.setEnabled(any(ch.channel_no == ch_no and ch.online for ch in sess.channels))
            dispatch = None
            if item.parent().parent() is None:
                dispatch = self._device_menu(menu.addMenu("设备管理"), dev, sess)
            chosen = menu.exec(self.device_tree.viewport().mapToGlobal(pos))
            if dispatch and chosen:
                dispatch(chosen)
            if chosen == act_pb:
                self._jump_to_playback(dev_id, ch_no)
            elif chosen == act_ptz:
                self._open_ptz(dev_id, ch_no)
            elif chosen == act_hide:
                self._set_hidden_channels(dev, set(dev.hidden_channels) ^ {ch_no})
            elif chosen == act_rename:
                self._edit_channel_name(dev, rename_user, ch_no)

    def _edit_channel_name(self, dev, user_id, number):
        if not self._require_manage_password():
            return
        session = self.device_manager.get_session(dev.id)
        channel = session.channel(number)
        title = "编辑通道名称"
        if channel is None or session.user_id != user_id:
            QMessageBox.warning(self, title, "连接已变更，请重新选择通道。")
            return
        target = f"{dev.display_name} · 通道 {channel.display_index}"
        name, accepted = QInputDialog.getText(self, title, f"{target}\n新名称", text=channel.name)
        name = name.strip()
        if not accepted or name == channel.name:
            return
        if not name or not name.isprintable():
            QMessageBox.warning(self, title, "名称不能为空或包含控制字符。")
            return
        if QMessageBox.question(
            self, title, f"将 {target} 的名称由“{channel.name}”改为“{name}”？\n"
            "此操作会直接修改设备配置，可能影响画面叠字及其他客户端。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        current = self.device_manager.get_session(dev.id).channel(number)
        if current is None or current.name != channel.name or current.ip_address != channel.ip_address:
            QMessageBox.warning(self, title, "通道信息已变更，请重新选择通道。")
            return
        try:
            self.device_manager.rename_channel(dev.id, user_id, number, name)
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, title, str(exc))
            return
        self.statusBar().showMessage(f"正在修改 {target} 的名称…", 10000)

    def _on_rename_finished(self, device_id, number, name, error):
        if self._closing:
            return
        if error:
            self.statusBar().clearMessage()
            QMessageBox.warning(self, "通道名称修改未确认", error)
            return
        self.video_grid.rename_channel(device_id, number, name)
        self.statusBar().showMessage(f"设备已确认通道名称 · {name}", 5000)

    def _device_menu(self, menu, dev, sess):
        dev_id = dev.id
        act_conn = menu.addAction(icon("video-camera" if sess.status == "online" else "link"),
                                  "预览此设备" if sess.status == "online" else "连接并预览")
        act_pb = menu.addAction(icon("play-circle"), "录像回放")
        act_pb.setEnabled(dev.enabled)
        act_web = menu.addAction(icon("link"), "打开网页管理")
        scan = menu.addAction("重新扫描通道")
        scan.setEnabled(sess.status == "online")
        show_hidden = menu.addAction(f"显示隐藏通道（{len(dev.hidden_channels)}）")
        show_hidden.setCheckable(True)
        show_hidden.setChecked(dev_id in self._show_hidden)
        show_hidden.setEnabled(bool(dev.hidden_channels))
        restore = menu.addAction("恢复全部隐藏通道")
        restore.setEnabled(bool(dev.hidden_channels))
        act_sync_time = menu.addAction(icon("reload"), "同步时间…")
        act_sync_time.setEnabled(sess.status == "online")
        act_disconnect = menu.addAction(icon("disconnect"), "断开此设备")
        act_disconnect.setEnabled(self.device_manager.is_requested(dev_id))
        act_disconnect_all = menu.addAction(icon("disconnect"), "断开全部设备")
        act_disconnect_all.setEnabled(any(
            self.device_manager.is_requested(item.id)
            for item in self.config.devices
        ))
        act_edit = menu.addAction(icon("edit"), "编辑设备")
        act_order = menu.addAction(icon("ordered-list"), "录像机排序…")
        act_channel_order = menu.addAction(icon("ordered-list"), "实时通道排序…")
        act_channel_order.setEnabled(sess.status == "online" and bool(sess.channels))
        act_del = menu.addAction(icon("delete"), "删除设备")

        act_pb.setVisible(self.can_play)
        for action in (act_web, scan, show_hidden, restore, act_sync_time, act_disconnect, act_disconnect_all,
                       act_edit, act_order, act_channel_order, act_del):
            action.setVisible(self.can_manage)

        def dispatch(chosen):
            if chosen == act_conn:
                self._activate_device(dev)
            elif chosen == act_pb and self.can_play:
                self._switch_tab(1, camera=(dev_id, None))
                self.playback_panel.choose_channels()
            elif not self.can_manage:
                return
            elif chosen == act_web:
                url = device_management_url(dev.host, dev.web_url)
                if url.isEmpty():
                    QMessageBox.warning(self, "无法打开网页管理", "请在“编辑设备”中检查设备地址或网页管理地址。")
                elif not QDesktopServices.openUrl(url):
                    QMessageBox.warning(self, "无法打开网页管理", "请检查 Windows 的默认浏览器设置。")
            elif chosen == scan:
                self.device_manager.refresh_connections({dev_id}, force=True)
                self.statusBar().showMessage("正在后台重新扫描通道", 3000)
            elif chosen == show_hidden:
                self._show_hidden.symmetric_difference_update({dev_id})
                self._rebuild_device_tree()
            elif chosen == restore:
                self._set_hidden_channels(dev, set())
            elif chosen == act_sync_time:
                self._open_device_time(dev)
            elif chosen == act_disconnect:
                if self.patrol.mode == "route":
                    self.patrol.stop()
                if self._playback_panel is not None:
                    self._playback_panel.stop_by_user(dev_id)
                if dev_id == self._active_device_id:
                    self._on_disconnect_current()
                else:
                    self.device_manager.disconnect_device(dev_id)
            elif chosen == act_disconnect_all:
                self._on_disconnect_all()
            elif chosen == act_edit:
                self._on_edit_selected_device()
            elif chosen == act_order:
                self._on_order_devices()
            elif chosen == act_channel_order:
                self._on_order_channels(dev)
            elif chosen == act_del:
                self._on_delete_selected_device()

        return dispatch

    def _hide_to_tray(self) -> None:
        self._save_layout()
        self.patrol.stop()
        if self._tray_icon is None:
            tray = QSystemTrayIcon(self.windowIcon(), self)
            tray.setToolTip(self.windowTitle())
            menu = QMenu(self)
            show_action = menu.addAction("显示主窗口", self.restore_from_tray)
            menu.setDefaultAction(show_action)
            menu.addAction("退出", self._exit_from_tray)
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            self._tray_icon = tray
        self._tray_icon.show()
        self.hide()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore_from_tray()

    def restore_from_tray(self) -> None:
        if self._closing:
            return
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        if self._tray_icon is not None:
            self._tray_icon.hide()

    def _exit_from_tray(self) -> None:
        self._exit_requested = True
        if self.close():
            QApplication.quit()

    def _finish_download_exit(self):
        if not self._closing and not self._downloads_active():
            if self.views.dirty:
                self.restore_from_tray()
            self._exit_from_tray()

    def _ask_close_action(self) -> str:
        prompt = QMessageBox(self)
        prompt.setWindowTitle("关闭 QuickReplay")
        prompt.setObjectName("ClosePrompt")
        pending = self._playback_panel is not None and self._playback_panel.exports.has_active_tasks()
        prompt.setText("退出将中断下载，最小化可继续。" if pending else "最小化后可继续监控。")
        remember = QCheckBox("记住我的选择")
        remember.setToolTip("可在「软件设置 → 基本设置」中修改")
        prompt.setCheckBox(remember)
        remember.setEnabled(self.can_manage)
        tray = QPushButton("最小化到托盘", prompt)
        tray.setProperty("accent", True)
        leave = QPushButton("退出程序", prompt)
        leave.setObjectName("ExitProgram")
        prompt.addButton(tray, QMessageBox.ButtonRole.AcceptRole)
        later = None
        if pending:
            remember.setEnabled(False)
            if self.can_export:
                later = prompt.addButton("下载完成后退出", QMessageBox.ButtonRole.ActionRole)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            tray.setEnabled(False)
        prompt.addButton(leave, QMessageBox.ButtonRole.DestructiveRole)
        cancel = prompt.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        prompt.setDefaultButton(tray)
        prompt.setEscapeButton(cancel)
        prompt.exec()
        clicked = prompt.clickedButton()
        action = "tray" if clicked is tray else "exit" if clicked is leave else "cancel"
        if self.can_export and later is not None and clicked is later:
            self.playback_panel.exports.request_exit()
            self.playback_panel.exports.showNormal()
            action = "cancel"
        save = remember.isChecked()
        prompt.deleteLater()
        if action != "cancel" and save and not self._commit_settings(close_action=action):
            return "cancel"
        return action

    def closeEvent(self, event) -> None:
        if self._closing:
            event.ignore()
            return
        asked = False
        if (
            self._minimize_to_tray and not self._exit_requested and not self.switch_login
            and not QApplication.instance().isSavingSession() and QSystemTrayIcon.isSystemTrayAvailable()
        ):
            action = self.config.close_action
            if action == "ask":
                action = self._ask_close_action()
                asked = True
            if action != "exit":
                event.ignore()
                if action == "tray":
                    self._hide_to_tray()
                return
        if not asked and not self.switch_login and not QApplication.instance().isSavingSession() and self._downloads_active():
            action = self._ask_close_action()
            if action != "exit":
                self._exit_requested = False
                event.ignore()
                if action == "tray":
                    self._hide_to_tray()
                return
        if not self.switch_login and not QApplication.instance().isSavingSession() and not self.views.can_leave():
            self._exit_requested = False
            event.ignore()
            return
        if self._preference_timer.isActive():
            self._flush_preferences()
        self._save_layout()
        self._closing = True
        self.access.stop()
        QApplication.instance().removeEventFilter(self)
        self.patrol.stop()
        self.tree_state.flush()
        self._tree_refresh.stop()
        if self._tray_icon is not None:
            self._tray_icon.hide()
        self._fullscreen_toolbar_timer.stop()
        close_session(self, self.video_grid, self.device_manager, self._playback_panel)
        super().closeEvent(event)
