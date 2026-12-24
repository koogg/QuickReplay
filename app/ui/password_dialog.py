from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QDate, QUrl
from PySide6.QtGui import QDesktopServices
from app import diagnostics
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.layouts import Layout
from app.ui.layout_editor import LayoutPage, grid_choices
from app import autostart
from app.config import (
    AUTO_STREAM, AUTO_STREAM_GRIDS, PREVIEW_LIMITS,
    LOG_RETENTION_RANGE,
    AppConfig,
    ConfigStore,
    PORTABLE_CONFIG_SUFFIX,
    PORTABLE_PASSWORD_MIN_LENGTH,
    WallLayout,
)
from app.security import MIN_PASSWORD_LENGTH, hash_password, verify_password, wall_password_error
from app.config import prune_grants, resolve_walls
from app.ui.accounts import AccountLogin, ViewerManager

class _PasswordPrompt(QDialog):
    """Modal password prompt that validates on the spot and never reveals the hash."""

    def __init__(
        self,
        stored: str,
        *,
        title: str,
        prompt: str,
        accept_text: str,
        reject_text: str,
        choices: list[tuple[str, WallLayout | None]] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self._stored = stored
        self.wall: WallLayout | None = None
        self.login_combo = None
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        prompt_label = QLabel(prompt)
        prompt_label.setWordWrap(True)
        layout.addWidget(prompt_label)

        if choices is not None:
            self.login_combo = QComboBox()
            for label, wall in choices:
                self.login_combo.addItem(label, wall)
            self.login_combo.setPlaceholderText("选择登录身份")
            self.login_combo.setCurrentIndex(-1)
            layout.addWidget(self.login_combo)

        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("密码")
        layout.addWidget(self.password_edit)

        self.error_label = QLabel()
        self.error_label.setStyleSheet("color: #f85149;")
        self.error_label.hide()
        layout.addWidget(self.error_label)

        buttons = QDialogButtonBox()
        self.accept_button = buttons.addButton(accept_text, QDialogButtonBox.ButtonRole.AcceptRole)
        self.accept_button.setProperty("accent", True)
        self.accept_button.setDefault(True)
        buttons.addButton(reject_text, QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._submit)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _submit(self) -> None:
        if not self.accept_button.isEnabled():
            return
        if self.login_combo is not None and self.login_combo.currentIndex() < 0:
            self.error_label.setText("请选择管理员或监控大屏。")
            self.error_label.show()
            return
        wall = self.login_combo.currentData() if self.login_combo is not None else None
        expected = wall.password_hash if wall is not None else self._stored
        if verify_password(self.password_edit.text(), expected):
            self.password_edit.clear()
            self.wall = wall
            self.accept()
            return
        self.error_label.setText("密码不正确，请重试。")
        self.error_label.show()
        self.password_edit.clear()
        self.password_edit.setFocus()
        if self.login_combo is not None:
            self.accept_button.setEnabled(False)
            QTimer.singleShot(1000, self, lambda: self.accept_button.setEnabled(True))


def request_open_password(parent, config: AppConfig) -> bool:
    """Startup gate; returns True when no open password is configured."""
    if not config.open_password:
        return True
    dialog = _PasswordPrompt(
        config.open_password,
        title="打开 QuickReplay",
        prompt="软件已设置打开密码，请输入密码后查看实时监控和录像回放。",
        accept_text="打开",
        reject_text="退出",
        parent=parent,
    )
    return dialog.exec() == QDialog.DialogCode.Accepted


def request_manage_password(parent, stored: str, *, using_open_password: bool = False) -> bool:
    """Gate configuration changes; returns True when no manage password is configured."""
    if not stored:
        return True
    dialog = _PasswordPrompt(
        stored,
        title="验证打开密码" if using_open_password else "验证管理密码",
        prompt="请输入当前打开密码，解锁软件设置。" if using_open_password else "请输入当前管理密码。",
        accept_text="确定",
        reject_text="取消",
        parent=parent,
    )
    return dialog.exec() == QDialog.DialogCode.Accepted


def request_session(parent, config: AppConfig, *, audit=None) -> tuple[bool, WallLayout | None]:
    if config.account_mode:
        dialog = AccountLogin(config, parent, audit=audit)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        return accepted and bool(dialog.identity) and (dialog.identity == "admin" or dialog.wall is not None), dialog.wall
    if not config.wall_access_enabled:
        return request_open_password(parent, config), None
    dialog = _PasswordPrompt(
        config.manage_password,
        title="登录 QuickReplay",
        prompt="请选择管理员或要观看的监控大屏，并输入对应密码。",
        accept_text="登录",
        reject_text="退出",
        choices=[("管理员", None), *((wall.name, wall) for wall in config.wall_layouts)],
        parent=parent,
    )
    return dialog.exec() == QDialog.DialogCode.Accepted, dialog.wall


class SecurityDialog(QDialog):
    """Edit login credentials and stage wall password resets for a single save."""

    def __init__(self, config: AppConfig, parent=None, *, store: ConfigStore | None = None):
        super().__init__(parent)
        self.config = config
        self._store = store
        self.config_imported = False
        self._wall_layouts = list(config.wall_layouts)
        self._remove_manage_password = False
        self._restore_wall_access = False
        self.setWindowTitle("软件设置")
        self.setObjectName("SecuritySettings")
        self.setModal(True)
        self.setMinimumWidth(840)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(14)

        tabs = QTabWidget()
        layout.addWidget(tabs)
        self.tabs = tabs
        self._add_startup_tab(tabs, config)
        self._add_storage_tab(tabs, config)
        self.admin_page = admin_page = QWidget()
        admin_page.setObjectName("AdminSecurityPage")
        admin_layout = QVBoxLayout(admin_page)
        admin_layout.setContentsMargins(14, 14, 14, 14)
        admin_layout.setSpacing(12)
        tabs.addTab(admin_page, "账号与安全")
        self.admin_hint = QLabel()
        self.admin_hint.setWordWrap(True)
        self.admin_hint.setProperty("muted", True)
        admin_layout.addWidget(self.admin_hint)

        self.manage_group, self.manage_edit, self.manage_confirm, self.manage_status = self._build_group(
            "管理密码", bool(config.manage_password), admin_layout
        )
        self.remove_manage_button = QPushButton("移除管理密码")
        self.remove_manage_button.setObjectName("RemoveManagePassword")
        self.remove_manage_button.setVisible(bool(config.manage_password))
        self.remove_manage_button.clicked.connect(self._toggle_manage_removal)
        self.manage_group.layout().addWidget(self.remove_manage_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.open_group, self.open_edit, self.open_confirm, _ = self._build_group(
            "打开密码", bool(config.open_password), admin_layout
        )
        self.open_off = QCheckBox("不启用打开密码")
        self.open_off.setChecked(not config.open_password)
        self.open_group.layout().addWidget(self.open_off)
        self.open_off.toggled.connect(self.open_edit.setDisabled)
        self.open_off.toggled.connect(self.open_confirm.setDisabled)
        self.open_edit.setDisabled(self.open_off.isChecked())
        self.open_confirm.setDisabled(self.open_off.isChecked())
        self.account_mode = QCheckBox("启用独立账号登录（管理员账号 admin）")
        self.account_mode.setChecked(config.account_mode)
        self.account_mode.setEnabled(not config.account_mode)
        self.viewers = config.viewers
        self.user_button = QPushButton("查看账号与通道授权…")
        self.user_button.clicked.connect(self._users)
        admin_layout.addWidget(self.account_mode)
        admin_layout.addWidget(self.user_button)
        admin_layout.addStretch(1)

        self._collections = {"views": list(config.views), "favorites": list(config.favorites)}
        self.layout_page = LayoutPage(self)
        self.picture_tabs = QTabWidget()
        self.picture_tabs.currentChanged.connect(lambda _: self.layout_page.preview())
        layout.addWidget(self.picture_tabs)
        self.picture_tabs.hide()
        self._lists = {}
        self._collection_page("views", "画面方案")
        self._collection_page("favorites", "收藏组")
        self.picture_tabs.addTab(self.layout_page, "分屏模板")
        self._refresh_collections(config.startup_connect_mode())

        self.wall_page = wall_page = QWidget()
        wall_page.setObjectName("WallSecurityPage")
        wall_layout = QVBoxLayout(wall_page)
        wall_layout.setContentsMargins(14, 14, 14, 14)
        wall_layout.setSpacing(12)
        wall_page.setParent(self)
        wall_page.hide()
        self.wall_access = QCheckBox("启用大屏密码登录")
        self.wall_access.setChecked(config.wall_access_enabled)
        self.wall_access.setVisible(config.wall_access_enabled or bool(self._wall_layouts))
        self.wall_access.toggled.connect(self._update_login_settings)
        wall_layout.addWidget(self.wall_access)
        self.layout_button = QPushButton("管理大屏布局…")
        self.layout_button.clicked.connect(self._manage_layouts)
        self.layout_button.setVisible(hasattr(parent, "device_manager"))
        wall_layout.addWidget(self.layout_button)
        wall_hint = QLabel("可新建、编辑、预览或导入布局。启用大屏密码登录后，观看人员使用对应大屏的查看密码登录。"
                           "布局和密码修改均在下方点击“保存”后生效。")
        wall_hint.setWordWrap(True)
        wall_hint.setProperty("muted", True)
        wall_layout.addWidget(wall_hint)
        self.wall_hint = wall_hint
        self.wall_users = QPushButton("分配查看账号与通道…")
        self.wall_users.clicked.connect(self._users)
        wall_layout.addWidget(self.wall_users)
        row = QHBoxLayout()
        self.wall_choice = QComboBox()
        for wall in self._wall_layouts:
            self.wall_choice.addItem(wall.name, wall.id)
        self.wall_choice.setVisible(bool(self._wall_layouts))
        row.addWidget(self.wall_choice, 1)
        self.reset_wall_button = QPushButton("重设查看密码")
        self.reset_wall_button.setVisible(bool(self._wall_layouts))
        self.reset_wall_button.clicked.connect(self._reset_wall_password)
        row.addWidget(self.reset_wall_button)
        wall_layout.addLayout(row)
        self.wall_status = QLabel()
        self.wall_status.setTextFormat(Qt.TextFormat.PlainText)
        self.wall_status.setWordWrap(True)
        wall_layout.addWidget(self.wall_status)
        wall_layout.addStretch(1)
        if self._store is not None:
            self._add_migration_tab(tabs)

        buttons = QDialogButtonBox()
        save = buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        save.setProperty("accent", True)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.account_mode.toggled.connect(self._account_controls)
        self._account_controls()
        tabs.setFocus()

    def show_wall_settings(self):
        self.picture_tabs.hide()
        self.tabs.show()
        self.setWindowTitle("大屏管理")
        if self.tabs.indexOf(self.wall_page) < 0:
            self.tabs.addTab(self.wall_page, "大屏管理")
        for i in range(self.tabs.count()):
            self.tabs.setTabVisible(i, self.tabs.widget(i) in (self.admin_page, self.wall_page))
        self.tabs.setCurrentWidget(self.wall_page)
        self.wall_page.show()

    def _add_startup_tab(self, tabs: QTabWidget, config: AppConfig) -> None:
        page = QWidget()
        page.setObjectName("StartupSecurityPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        scroll.setMinimumHeight(385)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        startup_form = QFormLayout()
        layout.addLayout(startup_form)
        tabs.addTab(scroll, "基本设置")
        self.preview_page = QWidget()
        preview_form = QFormLayout(self.preview_page)
        preview_form.setSpacing(12)
        tabs.addTab(self.preview_page, "预览与回放")

        form = QFormLayout()
        form.setSpacing(10)
        self.stream_choice = QComboBox()
        for value, label in (
            (0, "主码流（清晰，占用带宽高）"),
            (1, "子码流（流畅，适合多画面）"),
            (AUTO_STREAM, "自动（按分屏数量选择）"),
        ):
            self.stream_choice.addItem(label, value)
        self.stream_choice.setCurrentIndex(max(0, self.stream_choice.findData(config.stream_type)))
        self.detect_streams = QCheckBox("自动识别可用码流")
        self.detect_streams.setChecked(config.detect_streams)
        self.detect_streams.setToolTip("子码流不可用时尝试主码流。关闭后不自动切换码流。")
        self.remember_streams = QCheckBox("记忆通道码流能力")
        self.remember_streams.setChecked(config.remember_streams)
        self.remember_streams.setToolTip("主码流验证成功后，按失败次数记忆 1、7 或 30 天。仅本机保存，取消勾选并保存后清除。")
        detection = QHBoxLayout()
        detection.addWidget(self.detect_streams)
        detection.addWidget(self.remember_streams)
        form.addRow("码流识别", detection)
        self.redetect = QPushButton("重新检测码流能力")
        self.redetect.setCheckable(True)
        self.redetect.toggled.connect(lambda checked: self.redetect.setText(
            "保存后重新检测（点击取消）" if checked else "重新检测码流能力"))
        self.redetect.setToolTip("保存后清除本机记录，重新查询在线设备，并重试当前回退到主码流的通道。")
        detection.addWidget(self.redetect)
        for control in (self.remember_streams, self.redetect):
            control.setEnabled(config.detect_streams)
            self.detect_streams.toggled.connect(control.setEnabled)
        self.hide_motion_grid = QCheckBox("隐藏海康移动侦测绿色方格")
        self.hide_motion_grid.setChecked(config.hide_motion_grid)
        self.hide_motion_grid.setToolTip("仅控制本机预览叠加层，不修改设备端移动侦测或录像设置。")

        self.grid_choice = QComboBox()
        grid_choices(self.grid_choice, config.layouts, config.default_grid)
        self.grid_choice.setMaximumWidth(360)
        self.threshold_choice = QComboBox()
        for size in AUTO_STREAM_GRIDS:
            self.threshold_choice.addItem(f"{size} 画面及以上使用子码流", size)
        self.threshold_choice.setCurrentIndex(self.threshold_choice.findData(config.auto_stream_grid))
        preview_form.addRow("自动码流规则", self.threshold_choice)
        self.auto_hd = QCheckBox("自动码流时，重点窗口及大格位优先使用主码流")
        self.auto_hd.setChecked(config.auto_hd)
        self.hd_limit = QSpinBox()
        self.hd_limit.setRange(1, 64)
        self.hd_limit.setValue(config.hd_limit)
        self.hd_limit.setSuffix(" 路")
        self.hd_limit.setEnabled(config.auto_hd)
        self.auto_hd.toggled.connect(self.hd_limit.setEnabled)

        self.hardware_decode = QCheckBox("海康预览和回放优先尝试硬件解码")
        self.hardware_decode.setChecked(config.hardware_decode)
        self.hardware_decode.setToolTip("仅本机有效。若显卡或驱动不兼容，请关闭此项并重新打开画面。")
        form.addRow("视频解码", self.hardware_decode)
        self.aspect_choice = QComboBox()
        for label, key in (("保持原始比例（未知时按 16:9）", "original"), ("拉伸填充", "stretch"),
                           ("固定 16:9", "16:9"), ("固定 4:3", "4:3")):
            self.aspect_choice.addItem(label, key)
        self.aspect_choice.setCurrentIndex(self.aspect_choice.findData(config.aspect_mode))
        self.startup_choice = QComboBox()
        for value, label in (
            ("first", "只打开第一台启用的录像机"),
            ("all", "连接全部启用设备，预览第一台"),
            ("none", "不打开，等待手动连接"),
            ("last", "上次手动打开的方案（无记录时预览第一台）"),
        ):
            self.startup_choice.addItem(label, value)
        self.startup_choice.setCurrentIndex(
            max(0, self.startup_choice.findData(config.startup_connect_mode()))
        )
        self.autostart_box = QCheckBox("登录 Windows 后自动启动 QuickReplay")
        self.autostart_initial = False
        try:
            registered = autostart.registered_command()
            self.autostart_initial = registered == autostart.command()
            self.autostart_box.setChecked(self.autostart_initial)
            if registered and not self.autostart_initial:
                self.autostart_box.setText("开机启动当前版本（替换其他路径的 QuickReplay 启动项）")
            self.autostart_box.setToolTip("仅对当前 Windows 用户生效，启动后仍按原有设置验证密码。")
        except OSError as exc:
            self.autostart_box.setEnabled(False)
            self.autostart_box.setText("无法读取开机启动项")
            self.autostart_box.setToolTip(str(exc))
        startup_form.addRow("开机启动", self.autostart_box)
        startup_form.addRow("启动时", self.startup_choice)
        self.close_choice = QComboBox()
        for label, action in (("每次询问", "ask"), ("最小化到托盘", "tray"), ("退出程序", "exit")):
            self.close_choice.addItem(label, action)
        self.close_choice.setCurrentIndex(max(0, self.close_choice.findData(config.close_action)))
        startup_form.addRow("关闭主窗口时", self.close_choice)

        self.suspend_live = QCheckBox("回放时暂停主窗口预览，独立大屏和下载继续")
        self.suspend_live.setChecked(config.suspend_live_on_playback)
        preview_form.addRow("录像回放", self.suspend_live)
        self.channel_action = QComboBox()
        self.channel_action.addItem("定位并高亮", "locate")
        self.channel_action.addItem("单画面查看", "zoom")
        self.channel_action.setCurrentIndex(self.channel_action.findData(config.channel_double_click))
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(*LOG_RETENTION_RANGE)
        self.retention_spin.setSuffix(" 天")
        self.retention_spin.setValue(config.log_retention_days)
        self.tree_panel = QWidget()
        tree_form = QFormLayout(self.tree_panel)
        self.tree_mode = QComboBox()
        for key, title in (("remember", "记住上次展开状态"), ("expand", "全部展开"), ("collapse", "全部折叠")):
            self.tree_mode.addItem(title, key)
        self.tree_mode.setCurrentIndex(self.tree_mode.findData(config.tree_mode))
        tree_form.addRow("设备列表", self.tree_mode)
        self.tree_options = {}
        for key, title in (("compact_cameras", "单通道摄像头直接显示为可播放通道"),
                           ("expand_new_groups", "新分组默认展开"),
                           ("expand_new_recorders", "新录像机默认展开"),
                           ("remember_selection", "记住上次选中项"), ("show_device_ip", "设备列表显示 IP 地址")):
            box = QCheckBox(title)
            box.setChecked(getattr(config, key))
            self.tree_options[key] = box
            tree_form.addRow("", box)

        def update_tree_options():
            for key in ("expand_new_groups", "expand_new_recorders"):
                self.tree_options[key].setEnabled(self.tree_mode.currentData() == "remember")

        self.tree_mode.currentIndexChanged.connect(update_tree_options)
        update_tree_options()
        self.theme_choice = QComboBox()
        self.theme_choice.addItem("深色 · 藏青", "dark")
        self.theme_choice.addItem("浅色 · 雾蓝", "light")
        self.theme_choice.setCurrentIndex(self.theme_choice.findData(config.theme))
        startup_form.addRow("界面主题", self.theme_choice)
        self.debug_mode = QCheckBox("启用调试模式（保存后生效，保留 7 天，最多 500 MiB）")
        self.debug_mode.setChecked(config.debug_mode)
        self.debug_mode.setToolTip("记录大华通道查询、补查、缓存过期和列表显示结果。保存后可在「系统维护」导出调试日志。")
        startup_form.addRow("日志与诊断", self.debug_mode)
        self.remember_grid = QCheckBox("记住上次普通预览分屏（取消后使用固定默认分屏）")
        self.remember_grid.setChecked(config.remember_grid)
        preview_form.addRow("分屏策略", self.remember_grid)
        preview_form.addRow("默认分屏", self.grid_choice)
        self.grid_choice.setToolTip("仅用于普通预览，画面方案和大屏独立保存。")
        preview_form.insertRow(0, "默认码流", self.stream_choice)
        preview_form.addRow("高清优先", self.auto_hd)
        preview_form.addRow("高清格位上限", self.hd_limit)
        preview_form.addRow("画面显示比例", self.aspect_choice)
        tree_form.addRow("双击左侧通道", self.channel_action)
        form.addRow("预览叠加", self.hide_motion_grid)
        self.presets = QComboBox()
        profiles = [("快速预览（推荐）", ("balanced", 0)), ("稳定优先", ("compatible", 15))]
        saved = config.preview_mode, config.preview_buffer
        if saved not in [pair for _, pair in profiles]:
            profiles.append(("沿用原设置", saved))
        for name, pair in profiles:
            self.presets.addItem(name, pair)
            if pair == saved:
                self.presets.setCurrentIndex(self.presets.count() - 1)

        def describe_profile():
            mode, frames = self.presets.currentData()
            page, device = PREVIEW_LIMITS[mode]
            buffer = f"缓冲 {frames} 帧" if frames else "海康缓冲 1 帧，大华使用默认值"
            self.presets.setToolTip(f"同时起播：每屏 {page} 路，单台 {device} 路。{buffer}。"
                                    "仅影响新开的实时流，不改变回放和下载。")
        self.presets.currentIndexChanged.connect(describe_profile)
        describe_profile()
        tabs.addTab(self.tree_panel, "设备列表")
        performance = QWidget()
        tabs.addTab(performance, "性能与解码")
        performance_layout = QVBoxLayout(performance)
        performance_layout.addLayout(form)
        form.insertRow(0, "预览起播与缓冲", self.presets)
        self.advanced = QCheckBox("高级设置 · 取流超时")
        performance_layout.addWidget(self.advanced)
        panel = QWidget()
        timing = QFormLayout(panel)
        self.timeouts = {}
        for key, title, low, high in (("first_frame_timeout", "起播等待", 3, 30),
                                      ("preview_stall_timeout", "播放停滞", 10, 120),
                                      ("substream_timeout", "子码流等待", 1, 10)):
            if key == "substream_timeout":
                spin = QDoubleSpinBox()
                spin.setDecimals(1)
                spin.setSingleStep(0.1)
                spin.setToolTip("实际等待时间不超过起播等待时间")
            else:
                spin = QSpinBox()
            spin.setRange(low, high)
            spin.setSuffix(" 秒")
            spin.setValue(getattr(config, key))
            timing.addRow(title, spin)
            self.timeouts[key] = spin
        panel.hide()
        performance_layout.addWidget(panel)
        self.advanced.toggled.connect(panel.setVisible)
        performance_layout.addWidget(QLabel("解码与缓冲设置在下次打开视频流时生效。"))
        performance_layout.addStretch()
        preview_form.addRow(QLabel("分屏门槛和高清优先适用于所有使用自动码流的方案及大屏。"))
        hint = QLabel(
            "普通预览按分屏策略恢复。双击放大使用主码流，返回后恢复。解码设置在下次开流时生效。"
        )
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)
        layout.addStretch(1)

    def _add_storage_tab(self, tabs: QTabWidget, config: AppConfig) -> None:
        page = QWidget()
        tabs.addTab(page, "下载与抓图")
        form = QFormLayout(page)
        form.setContentsMargins(14, 14, 14, 14)
        form.setSpacing(12)
        advanced = QCheckBox("高级设置 · 下载并发")
        form.addRow(advanced)
        self.default_split = QComboBox()
        for minutes, label in ((0, "按原时段下载"), (30, "每 30 分钟分段"), (60, "每 1 小时分段")):
            self.default_split.addItem(label, minutes)
        self.default_split.setCurrentIndex(self.default_split.findData(config.split_minutes))
        form.insertRow(0, "默认分段方式", self.default_split)
        self.download_choice = QComboBox()
        self.download_choice.addItem("1 路（降低录像机负载）", 1)
        self.download_choice.addItem("2 路（并行下载）", 2)
        self.download_choice.setCurrentIndex(self.download_choice.findData(config.download_workers))
        form.addRow("同时下载", self.download_choice)
        form.setRowVisible(self.download_choice, False)
        advanced.toggled.connect(lambda checked: form.setRowVisible(self.download_choice, checked))

        def directory(label: str, current: str) -> QLineEdit:
            row = QHBoxLayout()
            field = QLineEdit(current)
            field.setReadOnly(True)
            field.setToolTip(current)
            field.textChanged.connect(field.setToolTip)
            row.addWidget(field, 1)
            browse = QPushButton("选择…")

            def choose():
                path = QFileDialog.getExistingDirectory(self, label, field.text())
                if path:
                    field.setText(str(Path(path)))

            browse.clicked.connect(choose)
            row.addWidget(browse)
            open_dir = QPushButton("打开目录")
            def reveal():
                from PySide6.QtCore import QUrl
                from PySide6.QtGui import QDesktopServices
                path = Path(field.text())
                if not field.text() or not path.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                    QMessageBox.information(self, "打开目录", "目录尚未创建或无法访问。")
            open_dir.clicked.connect(reveal)
            row.addWidget(open_dir)
            form.addRow(label, row)
            return field

        self.export_path = directory("录像导出目录", config.export_dir)
        self.capture_path = directory("抓图目录", config.capture_dir)
        if self._store is not None:
            reset = QPushButton("恢复默认目录")
            reset.clicked.connect(self._reset_directories)
            form.addRow("", reset)
        hint = QLabel("目录仅在本机生效，修改不会移动已有文件。批量下载时，MP4 封装与下载可同时进行。")
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        form.addRow(hint)

    def _reset_directories(self) -> None:
        self.export_path.setText(str(self._store.default_export_dir()))
        self.capture_path.setText(str(self._store.default_capture_dir()))

    def _add_migration_tab(self, tabs: QTabWidget) -> None:
        page = QWidget()
        page.setObjectName("MigrationSecurityPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)
        description = QLabel(
            "将已保存的设备、大屏和访问密码迁移到另一台电脑。导出的备份使用独立的迁移密码加密。"
            "导入会替换当前配置并重新登录，抓图和录像导出使用目标电脑的默认目录。"
        )
        description.setWordWrap(True)
        layout.addWidget(description)
        row = QHBoxLayout()
        export_button = QPushButton("导出配置…")
        import_button = QPushButton("导入配置…")
        export_button.clicked.connect(self._export_config)
        import_button.clicked.connect(self._import_config)
        row.addWidget(export_button)
        row.addWidget(import_button)
        row.addStretch()
        layout.addLayout(row)
        maintenance = QFormLayout()
        maintenance.addRow("本机日志保留", self.retention_spin)
        layout.addLayout(maintenance)
        dates = QHBoxLayout()
        today = QDate.currentDate()
        first, last = QDateEdit(today.addDays(-6)), QDateEdit(today)
        for control in (first, last):
            control.setCalendarPopup(True)
            control.setDisplayFormat("yyyy-MM-dd")
            dates.addWidget(control)
        export = QPushButton("导出调试日志…")
        folder = QPushButton("打开日志目录")
        dates.addWidget(export)
        dates.addWidget(folder)
        maintenance.addRow("诊断日期", dates)
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(diagnostics.directory))))

        def save_debug():
            path, _ = QFileDialog.getSaveFileName(self, "导出调试日志", "QuickReplay-debug.zip", "ZIP (*.zip)")
            if path:
                try:
                    diagnostics.archive(path, first.text(), last.text())
                except FileExistsError:
                    QMessageBox.warning(self, "导出调试日志", "文件已存在，请选择新文件名。")
                except (OSError, ValueError) as exc:
                    QMessageBox.warning(self, "导出调试日志", str(exc))
                else:
                    QMessageBox.information(self, "导出调试日志", "已导出所选日期的调试日志。")

        export.clicked.connect(save_debug)
        layout.addStretch()
        tabs.addTab(page, "系统维护")

    def _export_config(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出配置", f"QuickReplay{PORTABLE_CONFIG_SUFFIX}",
            f"QuickReplay 配置备份 (*{PORTABLE_CONFIG_SUFFIX})",
        )
        if not path:
            return
        destination = Path(path)
        if destination.suffix.lower() != PORTABLE_CONFIG_SUFFIX:
            QMessageBox.warning(self, "导出配置", f"请使用 {PORTABLE_CONFIG_SUFFIX} 文件扩展名。")
            return
        password, accepted = QInputDialog.getText(
            self, "设置迁移密码", f"迁移密码（至少 {PORTABLE_PASSWORD_MIN_LENGTH} 个字符）",
            QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return
        confirmation, accepted = QInputDialog.getText(
            self, "确认迁移密码", "再次输入迁移密码", QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return
        if password != confirmation:
            QMessageBox.warning(self, "导出配置", "两次输入的迁移密码不一致。")
            return
        try:
            self._store.export_portable(destination, self.config, password)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导出配置失败", str(exc))
            return
        QMessageBox.information(self, "导出配置", "加密备份已保存。请妥善保管迁移密码。")

    def _import_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入配置", "", f"QuickReplay 配置备份 (*{PORTABLE_CONFIG_SUFFIX})",
        )
        if not path:
            return
        password, accepted = QInputDialog.getText(
            self, "验证迁移密码", "输入导出时设置的迁移密码", QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return
        try:
            imported = self._store.read_portable(Path(path), password)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入配置失败", str(exc))
            return
        enabled_ids = {dev.id for dev in imported.devices if dev.enabled}
        missing = sum(ref.device_id not in enabled_ids for wall in imported.wall_layouts for ref in wall.channels)
        warning = f"其中 {missing} 个大屏位置关联了已停用或缺失的设备。\n" if missing else ""
        if self.config.account_mode and not imported.account_mode:
            QMessageBox.warning(self, "禁止降级", "该备份没有启用独立账号登录，无法覆盖当前账号权限。")
            return
        mode = ("独立账号登录" if imported.account_mode else "管理员及大屏密码" if imported.wall_access_enabled
                else "打开密码" if imported.open_password else "无需打开密码")
        answer = QMessageBox.question(
            self, "替换当前配置",
            f"备份包含 {len(imported.devices)} 台设备、{len(imported.wall_layouts)} 个大屏、{len(imported.viewers)} 个查看账号。\n"
            f"导入后登录方式为{mode}。\n{warning}"
            "导入将替换当前配置及访问密码，关闭当前会话，并按导入的密码设置重新登录。是否继续？",
            defaultButton=QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        guard = getattr(self, "before_import", None)
        if guard and not guard():
            return
        try:
            self._store.save(imported)
        except OSError as exc:
            QMessageBox.warning(self, "导入配置失败", str(exc))
            return
        self.config_imported = True
        self.accept()

    def _account_controls(self):
        active = self.account_mode.isChecked()
        self.user_button.setText(f"查看账号与通道授权（{len(self.viewers)}）…")
        self.user_button.setEnabled(active)
        self.wall_users.setVisible(active)
        self.remove_manage_button.setEnabled(not active)
        self.wall_access.setVisible(not active and (bool(self._wall_layouts) or self.config.wall_access_enabled))
        self.wall_choice.setVisible(not active and bool(self._wall_layouts))
        self.reset_wall_button.setVisible(not active and bool(self._wall_layouts))
        self.wall_hint.setText("独立账号模式下，新建大屏或添加通道后需明确授权。所有修改在下方保存后生效。"
                               if active else "布局和查看密码在下方保存后生效。创建大屏不会自动启用登录。")
        self._update_login_settings()

    def _users(self):
        cfg = replace(self.config, wall_layouts=self._wall_layouts, viewers=self.viewers,
                      account_mode=True, wall_access_enabled=True)
        dialog = ViewerManager(cfg, self)
        if dialog.exec():
            self.viewers = tuple(dialog.users)
            self._account_controls()
            self.wall_status.setText(f"已编辑 {len(self.viewers)} 个查看账号，请点击保存。")
        dialog.deleteLater()

    def _update_login_settings(self):
        self.open_group.setVisible(not self.wall_access.isChecked() and not self.account_mode.isChecked())
        if self.account_mode.isChecked():
            text = "admin 使用管理密码。查看者仅能查看授权通道。启用后关闭共享密码和免密入口，不能直接取消账号模式。"
        elif self._remove_manage_password:
            text = "保存后将移除管理密码。已启用的大屏密码登录会暂停，大屏布局和查看密码会保留。"
        elif self.wall_access.isChecked():
            text = "管理密码用于登录管理员。留空可保留现有密码。"
        else:
            text = "打开密码用于启动软件，管理密码用于验证设备管理和软件设置等操作。"
        self.admin_hint.setText(text)

    def _toggle_manage_removal(self) -> None:
        self._remove_manage_password = not self._remove_manage_password
        if self._remove_manage_password:
            self._restore_wall_access = self.wall_access.isChecked()
            self.wall_access.setChecked(False)
        else:
            self.wall_access.setChecked(self._restore_wall_access)
        self.account_mode.setDisabled(self._remove_manage_password or self.config.account_mode)
        self.wall_access.setDisabled(self._remove_manage_password)
        self.manage_edit.setDisabled(self._remove_manage_password)
        self.manage_confirm.setDisabled(self._remove_manage_password)
        self.manage_status.setText("保存后移除" if self._remove_manage_password else "已设置")
        self.remove_manage_button.setText("撤销移除" if self._remove_manage_password else "移除管理密码")
        self._update_login_settings()

    def _collection_page(self, kind, name):
        page = QWidget()
        self.picture_tabs.addTab(page, name)
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("双击编辑。可在编辑窗口拖动排序，点击下方保存后生效。"))
        box = self._lists[kind] = QListWidget()
        layout.addWidget(box)
        if kind == "favorites":
            order = QHBoxLayout()
            order.addStretch()
            for title, delta in (("上移收藏组", -1), ("下移收藏组", 1)):
                button = QPushButton(title)
                button.clicked.connect(lambda checked=False, step=delta: self._move_group(step))
                order.addWidget(button)
            layout.addLayout(order)
        row = QHBoxLayout()
        layout.addLayout(row)
        labels = [("新建", "new"), ("编辑", "edit"), ("复制", "copy"), ("删除", "delete"),
                  ("创建关联大屏" if kind == "views" else "保存为画面方案", "convert")]
        box.itemDoubleClicked.connect(lambda *_: self._edit_collection(kind, "edit"))
        for label, action in labels:
            button = QPushButton(label)
            button.clicked.connect(lambda _, task=action: self._edit_collection(kind, task))
            row.addWidget(button)

    def _move_group(self, delta):
        box = self._lists["favorites"]
        groups = self._collections["favorites"]
        row = box.currentRow()
        if row >= 0 and 0 <= row + delta < len(groups):
            groups.insert(row + delta, groups.pop(row))
            self._refresh_collections(self.startup_choice.currentData())
            box.setCurrentRow(row + delta)

    def _refresh_collections(self, startup):
        while self.startup_choice.count() > 4:
            self.startup_choice.removeItem(4)
        self.startup_choice.addItem("全部收藏", "favorites")
        for kind, box in self._lists.items():
            selection = box.currentRow()
            box.clear()
            for item in self._collections[kind]:
                prefix = "收藏组" if kind == "favorites" else "画面方案"
                self.startup_choice.addItem(f"{prefix} · {item.name}", item.id)
                count = f"{len(item.channels)} 路"
                if kind == "views":
                    count += f" · {item.page_size} 画面 · {len(item.empty_slots)} 空位"
                box.addItem(f"{item.name}    {count}")
            if box.count():
                box.setCurrentRow(min(max(0, selection), box.count()-1))
        index = self.startup_choice.findData(startup)
        self.startup_choice.setCurrentIndex(index if index >= 0 else self.startup_choice.findData("none"))

    def _edit_collection(self, kind, action):
        from app.ui.wall_dialog import WallEditor

        row = self._lists[kind].currentRow()
        items = self._collections[kind]
        if row < 0 and action != "new":
            return
        current = items[row] if row >= 0 else None
        if action == "delete":
            linked = [wall.name for wall in self._wall_layouts if wall.source_view == current.id]
            if linked:
                QMessageBox.warning(self, "方案正在使用", "请先将下列大屏改为独立配置或更换关联方案。\n" + "、".join(linked))
                return
            refs = []
            if self.startup_choice.currentData() == current.id:
                refs.append("启动目标将改为手动连接")
            if current.id == self.config.last_view:
                refs.append("上次方案记录将清除")
            if "group:" + current.id in self.config.patrol_targets:
                refs.append("轮巡将移除此项")
            detail = "。".join(refs)
            if QMessageBox.question(self, "确认删除", f"删除“{current.name}”？不会删除录像机。{detail}") != QMessageBox.StandardButton.Yes:
                return
            items.pop(row)
        else:
            manager = getattr(self.parentWidget(), "device_manager", None)
            if not manager:
                return
            target = kind
            if action == "convert":
                target = "views" if kind == "favorites" else "wall"
            if target == "wall" and (not self.config.manage_password or self._remove_manage_password):
                QMessageBox.information(self, "复制为大屏", "请先设置并保存管理密码。")
                return
            draft = replace(self.config, layouts=self.layout_page.items, account_mode=self.account_mode.isChecked(),
                            wall_layouts=self._wall_layouts, **self._collections)
            editor = WallEditor(draft, manager, current if action == "edit" else None, self,
                                template=current if action in ("copy", "convert") else None, kind=target)
            accepted = editor.exec()
            result = editor.result_layout
            editor.deleteLater()
            if not accepted or result is None:
                return
            if target == "wall":
                self._wall_layouts.append(result)
                self.wall_choice.addItem(result.name, result.id)
                self.wall_choice.show()
                self.wall_access.show()
                self.reset_wall_button.show()
                self._account_controls()
                self.show_wall_settings()
                self.wall_status.setText("已创建大屏。请确认登录选项后保存。")
            elif action == "edit":
                items[row] = result
                self._wall_layouts = resolve_walls(self._wall_layouts, self._collections["views"])
            else:
                self._collections[target].append(result)
        self._refresh_collections(self.startup_choice.currentData())

    def _manage_layouts(self) -> None:
        from app.ui.wall_dialog import WallManagerDialog

        if not self._wall_layouts and (self._remove_manage_password or not self.config.manage_password):
            QMessageBox.information(self, "大屏管理", "创建首个大屏前，请在“账号与安全”中设置并保存管理密码。")
            self.tabs.setCurrentWidget(self.admin_page)
            return
        draft = replace(self.config, layouts=self.layout_page.items, wall_layouts=list(self._wall_layouts),
                        views=self._collections["views"],
                        viewers=self.viewers, account_mode=self.account_mode.isChecked(),
                        wall_access_enabled=self.wall_access.isChecked())
        dialog = WallManagerDialog(draft, None, self.parentWidget().device_manager, self)
        dialog.exec()
        dialog.deleteLater()
        if draft.wall_layouts == self._wall_layouts and draft.viewers == self.viewers:
            return
        selected = self.wall_choice.currentData()
        self._wall_layouts = draft.wall_layouts
        self.wall_choice.clear()
        for wall in self._wall_layouts:
            self.wall_choice.addItem(wall.name, wall.id)
        self.wall_choice.setCurrentIndex(max(0, self.wall_choice.findData(selected)))
        self.wall_choice.setVisible(bool(self._wall_layouts))
        self.reset_wall_button.setVisible(bool(self._wall_layouts))
        self.wall_access.setVisible(bool(self._wall_layouts) or self.config.wall_access_enabled)
        self.wall_access.setChecked(draft.wall_access_enabled and not self._remove_manage_password)
        self.viewers = draft.viewers
        self._account_controls()
        old = {(w.id, ch.device_id, ch.channel_no) for w in self.config.wall_layouts for ch in w.channels}
        new = {(w.id, ch.device_id, ch.channel_no) for w in self._wall_layouts for ch in w.channels}
        affected = [u.name for u in self.config.viewers if set(u.grants) & (old - new)]
        message = f"相对已保存配置新增 {len(new-old)} 路，移除 {len(old-new)} 路。"
        if affected:
            message += "保存后将撤销相关通道授权：" + "、".join(affected)
        self.wall_status.setText(message + " 点击下方“保存”后生效。")

    def _reset_wall_password(self) -> None:
        index = self.wall_choice.currentIndex()
        if index < 0:
            return
        wall = self._wall_layouts[index]
        dialog = QDialog(self)
        dialog.setWindowTitle(f"重设查看密码 · {wall.name}")
        dialog.setMinimumWidth(380)
        form = QFormLayout(dialog)
        password, confirm = QLineEdit(), QLineEdit()
        for field in (password, confirm):
            field.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("新密码", password)
        form.addRow("确认密码", confirm)
        buttons = QDialogButtonBox()
        buttons.addButton("确定", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        form.addRow(buttons)

        def submit() -> None:
            error = wall_password_error(
                password.text(), confirm.text(),
                [self.config.manage_password, *(item.password_hash for item in self._wall_layouts if item.id != wall.id)],
            )
            if error:
                QMessageBox.warning(dialog, "重设查看密码", error)
                return
            self._wall_layouts[index] = replace(wall, password_hash=hash_password(password.text()))
            dialog.accept()

        buttons.accepted.connect(submit)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec():
            self.wall_status.setText("已修改查看密码。点击下方“保存”后生效。")
        dialog.deleteLater()

    def _build_group(
        self, title: str, configured: bool, parent_layout: QVBoxLayout
    ) -> tuple[QGroupBox, QLineEdit, QLineEdit, QLabel]:
        group = QGroupBox(title)
        form = QVBoxLayout(group)
        form.setContentsMargins(12, 10, 12, 12)
        form.setSpacing(8)

        state = QLabel("已设置" if configured else "未设置")
        state.setProperty("muted", True)
        form.addWidget(state)

        new_edit = QLineEdit()
        new_edit.setEchoMode(QLineEdit.EchoMode.Password)
        new_edit.setPlaceholderText(
            "输入新密码" if not configured else "输入新密码，留空保持不变"
        )
        confirm = QLineEdit()
        confirm.setEchoMode(QLineEdit.EchoMode.Password)
        confirm.setPlaceholderText("再次输入新密码")

        for label, edit in (("新密码", new_edit), ("确认密码", confirm)):
            row = QHBoxLayout()
            name = QLabel(label)
            name.setFixedWidth(64)
            row.addWidget(name)
            row.addWidget(edit, 1)
            form.addLayout(row)

        parent_layout.addWidget(group)
        return group, new_edit, confirm, state

    def _resolve(self, edit: QLineEdit, confirm: QLineEdit, current: str) -> str | None:
        value = edit.text()
        if value != confirm.text():
            QMessageBox.warning(self, "软件设置", "两次输入的密码不一致。")
            confirm.setFocus()
            return None
        if not value and current:
            return current
        if len(value) < MIN_PASSWORD_LENGTH:
            QMessageBox.warning(self, "软件设置", f"密码至少需要 {MIN_PASSWORD_LENGTH} 个字符。")
            edit.setFocus()
            return None
        return hash_password(value)

    def _save(self) -> None:
        account = self.account_mode.isChecked()
        if not account and (self.config.account_mode or self.viewers or any(not w.password_hash for w in self._wall_layouts)):
            QMessageBox.warning(self, "账号管理", "存在独立账号或仅支持账号授权的大屏，请启用独立账号登录，或取消本次修改。")
            return
        wall_access_enabled = account or self.wall_access.isChecked()
        open_password = self.config.open_password
        if not wall_access_enabled:
            open_password = "" if self.open_off.isChecked() else self._resolve(
                self.open_edit, self.open_confirm, self.config.open_password,
            )
        if open_password is None:
            return
        manage_password = ""
        editing_manage = bool(self.manage_edit.text() or self.manage_confirm.text())
        if not self._remove_manage_password and (self.config.manage_password or editing_manage):
            manage_password = self._resolve(self.manage_edit, self.manage_confirm, self.config.manage_password)
        if manage_password is None:
            return
        if wall_access_enabled and not manage_password:
            QMessageBox.warning(self, "软件设置", "启用登录保护前，请先设置管理密码。")
            return
        if manage_password and self.manage_edit.text() and any(
            verify_password(self.manage_edit.text(), wall.password_hash) for wall in self._wall_layouts
        ):
            QMessageBox.warning(self, "软件设置", "管理密码须与各大屏密码不同。")
            return
        if account:
            if self.manage_edit.text() and any(verify_password(self.manage_edit.text(), u.password_hash) for u in self.viewers):
                QMessageBox.warning(self, "账号管理", "管理密码不能与查看账号相同。")
                return
            if not self.config.account_mode:
                password, ok = QInputDialog.getText(self, "确认启用独立账号",
                    "启用后仅支持账号登录，旧共享密码失效。请输入保存后的 admin 管理密码确认：",
                    QLineEdit.EchoMode.Password)
                if not ok:
                    return
                if not verify_password(password, manage_password):
                    QMessageBox.warning(self, "账号管理", "管理密码验证失败，未启用。")
                    return
        pausing = self.config.wall_access_enabled and not wall_access_enabled
        if self._remove_manage_password or pausing:
            action = "移除管理密码" if self._remove_manage_password else "暂停大屏密码登录"
            details = [f"确定{action}？"]
            if pausing:
                details.append("大屏密码登录将暂停，现有布局与查看密码会保留。")
            if not open_password:
                details.append("下次启动软件将直接进入普通界面。")
            else:
                details.append("下次启动软件将验证打开密码。")
            answer = QMessageBox.question(
                self, action, "\n".join(details), defaultButton=QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if account:
            self._wall_layouts = [replace(w, password_hash="") for w in self._wall_layouts]
        self.config.account_mode = account
        self.config.viewers = prune_grants(self.viewers, self._wall_layouts, self.config.devices) if account else ()
        self.config.open_password = "" if account else open_password
        self.config.manage_password = manage_password
        self.config.wall_access_enabled = wall_access_enabled
        self.config.wall_layouts = self._wall_layouts
        self.config.views = self._collections["views"]
        self.config.favorites = self._collections["favorites"]
        if not any(v.id == self.config.last_view for v in self.config.views):
            self.config.last_view = ""
        self.config.aspect_mode = self.aspect_choice.currentData()
        self.config.stream_type = int(self.stream_choice.currentData())
        self.config.auto_stream_grid = self.threshold_choice.currentData()
        self.config.layouts = self.layout_page.items
        self.config.theme = self.theme_choice.currentData()
        self.config.channel_double_click = self.channel_action.currentData()
        self.config.remember_grid = self.remember_grid.isChecked()
        grid = self.grid_choice.currentData()
        self.config.default_layout = grid.id if isinstance(grid, Layout) else ""
        if isinstance(grid, int):
            self.config.grid_size = grid
        self.config.auto_hd = self.auto_hd.isChecked()
        self.config.hd_limit = self.hd_limit.value()
        for key, spin in self.timeouts.items():
            setattr(self.config, key, spin.value())
        self.config.split_minutes = self.default_split.currentData()
        self.config.download_workers = self.download_choice.currentData()
        self.config.preview_mode, self.config.preview_buffer = self.presets.currentData()
        self.config.tree_mode = self.tree_mode.currentData()
        for key, box in self.tree_options.items():
            setattr(self.config, key, box.isChecked())
        self.config.hardware_decode = self.hardware_decode.isChecked()
        self.config.detect_streams = self.detect_streams.isChecked()
        self.config.remember_streams = self.remember_streams.isChecked()
        self.config.hide_motion_grid = self.hide_motion_grid.isChecked()
        self.config.close_action = self.close_choice.currentData()
        self.config.export_dir = self.export_path.text()
        self.config.capture_dir = self.capture_path.text()
        self.config.set_startup_connect_mode(str(self.startup_choice.currentData()))
        self.config.suspend_live_on_playback = self.suspend_live.isChecked()
        self.config.debug_mode = self.debug_mode.isChecked()
        self.config.log_retention_days = int(self.retention_spin.value())
        super().accept()
