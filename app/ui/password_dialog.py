from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.config import (
    AUTO_STREAM, AUTO_STREAM_GRIDS, GRID_SIZES,
    LOG_RETENTION_RANGE,
    AppConfig,
    ConfigStore,
    PORTABLE_CONFIG_SUFFIX,
    PORTABLE_PASSWORD_MIN_LENGTH,
    WallLayout,
)
from app.security import MIN_PASSWORD_LENGTH, hash_password, verify_password, wall_password_error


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
        prompt="请输入当前打开密码，解锁配置管理。" if using_open_password else "请输入当前管理密码。",
        accept_text="确定",
        reject_text="取消",
        parent=parent,
    )
    return dialog.exec() == QDialog.DialogCode.Accepted


def request_session(parent, config: AppConfig) -> tuple[bool, WallLayout | None]:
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
        self.setWindowTitle("配置管理")
        self.setObjectName("SecuritySettings")
        self.setModal(True)
        self.setMinimumWidth(610)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(14)

        tabs = QTabWidget()
        layout.addWidget(tabs)
        admin_page = QWidget()
        admin_page.setObjectName("AdminSecurityPage")
        admin_layout = QVBoxLayout(admin_page)
        admin_layout.setContentsMargins(14, 14, 14, 14)
        admin_layout.setSpacing(12)
        tabs.addTab(admin_page, "登录与管理员")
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
        admin_layout.addStretch(1)

        wall_page = QWidget()
        wall_page.setObjectName("WallSecurityPage")
        wall_layout = QVBoxLayout(wall_page)
        wall_layout.setContentsMargins(14, 14, 14, 14)
        wall_layout.setSpacing(12)
        tabs.addTab(wall_page, "大屏查看密码")
        self.wall_access = QCheckBox("启用大屏密码登录")
        self.wall_access.setChecked(config.wall_access_enabled)
        self.wall_access.setVisible(config.wall_access_enabled or bool(self._wall_layouts))
        self.wall_access.toggled.connect(self._update_login_settings)
        wall_layout.addWidget(self.wall_access)
        wall_hint = QLabel(
            "启用后，管理员使用管理密码登录，观看人员使用对应大屏的查看密码登录。"
            if self._wall_layouts else "请在“大屏管理”中新建大屏。创建后可在这里重设它的查看密码。"
        )
        wall_hint.setWordWrap(True)
        wall_hint.setProperty("muted", True)
        wall_layout.addWidget(wall_hint)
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
        self.wall_status.setWordWrap(True)
        wall_layout.addWidget(self.wall_status)
        wall_layout.addStretch(1)
        self._add_startup_tab(tabs, config)
        self._add_storage_tab(tabs, config)
        if self._store is not None:
            self._add_migration_tab(tabs)

        buttons = QDialogButtonBox()
        save = buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        save.setProperty("accent", True)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._update_login_settings()
        tabs.setFocus()

    def _add_startup_tab(self, tabs: QTabWidget, config: AppConfig) -> None:
        page = QWidget()
        page.setObjectName("StartupSecurityPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)
        tabs.addTab(page, "启动与显示")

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
        form.addRow("默认码流", self.stream_choice)

        self.grid_choice = QComboBox()
        for size in GRID_SIZES:
            self.grid_choice.addItem(f"{size} 画面", size)
        self.grid_choice.setCurrentIndex(self.grid_choice.findData(config.grid_size))
        form.addRow("默认分屏", self.grid_choice)
        self.threshold_choice = QComboBox()
        for size in AUTO_STREAM_GRIDS:
            self.threshold_choice.addItem(f"{size} 画面及以上使用子码流", size)
        self.threshold_choice.setCurrentIndex(self.threshold_choice.findData(config.auto_stream_grid))
        form.addRow("自动码流规则", self.threshold_choice)

        self.preview_choice = QComboBox()
        for value, label in (("compatible", "兼容（每屏 4 路，单台 2 路）"),
                             ("balanced", "均衡（每屏 6 路，单台 4 路）"),
                             ("fast", "高性能（每屏 8 路，单台 4 路）")):
            self.preview_choice.addItem(label, value)
        self.preview_choice.setCurrentIndex(self.preview_choice.findData(config.preview_mode))
        self.preview_choice.setToolTip("限制同一窗口内同时启动的预览数，不限制已播放的画面数量。")
        form.addRow("预览启动并发", self.preview_choice)
        self.startup_choice = QComboBox()
        for value, label in (
            ("first", "只打开第一台启用的录像机"),
            ("all", "打开全部已启用录像机"),
            ("none", "不打开，等待手动连接"),
        ):
            self.startup_choice.addItem(label, value)
        self.startup_choice.setCurrentIndex(
            max(0, self.startup_choice.findData(config.startup_connect_mode()))
        )
        form.addRow("启动时", self.startup_choice)

        self.suspend_live = QCheckBox("回放时暂停实时取流，返回实时后恢复")
        self.suspend_live.setChecked(config.suspend_live_on_playback)
        form.addRow("节省带宽", self.suspend_live)
        self.retention_spin = QSpinBox()
        self.retention_spin.setRange(*LOG_RETENTION_RANGE)
        self.retention_spin.setSuffix(" 天")
        self.retention_spin.setValue(config.log_retention_days)
        form.addRow("日志保留", self.retention_spin)
        layout.addLayout(form)

        hint = QLabel(
            "分屏和码流保存后立即生效。自动码流规则同时适用于选择自动模式的大屏，放大时使用主码流。"
            "启动连接方式在下次登录时生效。"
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
        self.download_choice = QComboBox()
        self.download_choice.addItem("1 路（降低录像机负载）", 1)
        self.download_choice.addItem("2 路（并行下载）", 2)
        self.download_choice.setCurrentIndex(self.download_choice.findData(config.download_workers))
        form.addRow("同时下载", self.download_choice)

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
        layout.addStretch()
        tabs.addTab(page, "配置迁移")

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
        mode = "管理员及大屏密码" if imported.wall_access_enabled else ("打开密码" if imported.open_password else "无需打开密码")
        answer = QMessageBox.question(
            self, "替换当前配置",
            f"备份包含 {len(imported.devices)} 台设备、{len(imported.wall_layouts)} 个大屏。\n"
            f"导入后登录方式为{mode}。\n{warning}"
            "导入将替换当前配置及访问密码，关闭当前会话，并按导入的密码设置重新登录。是否继续？",
            defaultButton=QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._store.save(imported)
        except OSError as exc:
            QMessageBox.warning(self, "导入配置失败", str(exc))
            return
        self.config_imported = True
        self.accept()

    def _update_login_settings(self) -> None:
        self.open_group.setVisible(not self.wall_access.isChecked())
        if self._remove_manage_password:
            text = "保存后将移除管理密码。已启用的大屏密码登录会暂停，大屏布局和查看密码会保留。"
        elif self.wall_access.isChecked():
            text = "管理密码用于登录管理员。留空可保留现有密码。"
        else:
            text = "打开密码用于启动软件，管理密码用于验证设备管理和配置管理等操作。"
        self.admin_hint.setText(text)

    def _toggle_manage_removal(self) -> None:
        self._remove_manage_password = not self._remove_manage_password
        if self._remove_manage_password:
            self._restore_wall_access = self.wall_access.isChecked()
            self.wall_access.setChecked(False)
        else:
            self.wall_access.setChecked(self._restore_wall_access)
        self.wall_access.setDisabled(self._remove_manage_password)
        self.manage_edit.setDisabled(self._remove_manage_password)
        self.manage_confirm.setDisabled(self._remove_manage_password)
        self.manage_status.setText("保存后移除" if self._remove_manage_password else "已设置")
        self.remove_manage_button.setText("撤销移除" if self._remove_manage_password else "移除管理密码")
        self._update_login_settings()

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
            QMessageBox.warning(self, "配置管理", "两次输入的密码不一致。")
            confirm.setFocus()
            return None
        if not value and current:
            return current
        if len(value) < MIN_PASSWORD_LENGTH:
            QMessageBox.warning(self, "配置管理", f"密码至少需要 {MIN_PASSWORD_LENGTH} 个字符。")
            edit.setFocus()
            return None
        return hash_password(value)

    def _save(self) -> None:
        wall_access_enabled = self.wall_access.isChecked()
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
            QMessageBox.warning(self, "配置管理", "启用大屏密码登录前，请先设置管理密码。")
            return
        if manage_password and self.manage_edit.text() and any(
            verify_password(self.manage_edit.text(), wall.password_hash) for wall in self._wall_layouts
        ):
            QMessageBox.warning(self, "配置管理", "管理密码须与各大屏密码不同。")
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
        self.config.open_password = open_password
        self.config.manage_password = manage_password
        self.config.wall_access_enabled = wall_access_enabled
        self.config.wall_layouts = self._wall_layouts
        self.config.stream_type = int(self.stream_choice.currentData())
        self.config.auto_stream_grid = self.threshold_choice.currentData()
        self.config.grid_size = self.grid_choice.currentData()
        self.config.download_workers = self.download_choice.currentData()
        self.config.preview_mode = self.preview_choice.currentData()
        self.config.export_dir = self.export_path.text()
        self.config.capture_dir = self.capture_path.text()
        self.config.set_startup_connect_mode(str(self.startup_choice.currentData()))
        self.config.suspend_live_on_playback = self.suspend_live.isChecked()
        self.config.log_retention_days = int(self.retention_spin.value())
        super().accept()
