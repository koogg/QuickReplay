from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout,
)

from app.config import GRID_SIZES, AppConfig, ConfigStore, WallChannel, WallLayout
from app.device_manager import DeviceManager
from app.security import MIN_WALL_PASSWORD_LENGTH, hash_password, wall_password_error
from app.ui.wall_window import WallWindow


class WallEditor(QDialog):
    def __init__(self, config: AppConfig, manager: DeviceManager, wall: WallLayout | None, parent=None):
        super().__init__(parent)
        self.config = config
        self.manager = manager
        self.wall = wall
        self.result_layout = None
        self.devices = {device.id: device for device in config.devices if device.enabled}
        self.setWindowTitle("编辑大屏" if wall else "新建大屏")
        self.resize(760, 530)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(wall.name if wall else "")
        self.grid_size = QComboBox()
        self.grid_size.addItem("自动选择分屏", 0)
        for size in GRID_SIZES:
            self.grid_size.addItem(f"{size} 画面", size)
        self.grid_size.setCurrentIndex(self.grid_size.findData(wall.grid_size if wall else 0))
        self.password = QLineEdit(self)
        self.confirm = QLineEdit(self)
        for field in (self.password, self.confirm):
            field.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("大屏名称", self.name)
        form.addRow("分屏布局", self.grid_size)
        if wall is None:
            self.password.setPlaceholderText(f"至少 {MIN_WALL_PASSWORD_LENGTH} 个字符")
            form.addRow("初始查看密码", self.password)
            form.addRow("确认密码", self.confirm)
        else:
            self.password.hide()
            self.confirm.hide()
            form.addRow(QLabel("查看密码可在“配置管理 → 大屏查看密码”中重设。"))
        layout.addLayout(form)

        columns = QHBoxLayout()
        source = QVBoxLayout()
        source.addWidget(QLabel("录像机通道"))
        device_row = QHBoxLayout()
        self.device_combo = QComboBox()
        for device in self.devices.values():
            self.device_combo.addItem(device.name, device.id)
        device_row.addWidget(self.device_combo, 1)
        self.connect_button = QPushButton("连接录像机")
        self.connect_button.clicked.connect(self._connect_device)
        device_row.addWidget(self.connect_button)
        source.addLayout(device_row)
        self.source_status = QLabel()
        source.addWidget(self.source_status)
        self.available = QListWidget()
        self.available.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.available.itemDoubleClicked.connect(self._add_channel)
        source.addWidget(self.available, 1)
        add_button = QPushButton("添加所选通道")
        add_button.clicked.connect(self._add_selected)
        source.addWidget(add_button)
        columns.addLayout(source, 1)

        target = QVBoxLayout()
        target.addWidget(QLabel("大屏通道（拖动排序）"))
        self.selected = QListWidget()
        self.selected.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.selected.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.selected.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        target.addWidget(self.selected, 1)
        remove_button = QPushButton("移除所选通道")
        remove_button.clicked.connect(self._remove_selected)
        target.addWidget(remove_button)
        columns.addLayout(target, 1)
        layout.addLayout(columns, 1)
        if wall:
            for channel in wall.channels:
                self._append_channel(channel)

        buttons = QDialogButtonBox()
        buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.device_combo.currentIndexChanged.connect(self._show_channels)
        self.manager.device_updated.connect(self._on_device_updated)
        self._show_channels()

    def _on_device_updated(self, device_id: str) -> None:
        if device_id == self.device_combo.currentData():
            self._show_channels()

    def _connect_device(self) -> None:
        device = self.devices.get(self.device_combo.currentData())
        if device is not None:
            self.manager.connect_device(device)

    def _show_channels(self) -> None:
        self.available.clear()
        device = self.devices.get(self.device_combo.currentData())
        self.connect_button.setEnabled(device is not None)
        if device is None:
            self.source_status.setText("请先添加并启用录像机")
            return
        session = self.manager.get_session(device.id)
        status = {
            "offline": "连接录像机后可选择通道", "connecting": "正在连接…",
            "error": "连接失败，请重试或检查设备设置", "online": f"{len(session.channels)} 路通道",
        }
        self.source_status.setText(status[session.status])
        self.connect_button.setEnabled(session.status in ("offline", "error"))
        for channel in device.ordered_channels(session.channels):
            label = device.channel_label(channel)
            item = QListWidgetItem(label if channel.online else f"{label}（离线）", self.available)
            item.setData(Qt.ItemDataRole.UserRole, WallChannel(device.id, channel.channel_no, label))

    def _ordered_channels(self) -> tuple[WallChannel, ...]:
        return tuple(self.selected.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.selected.count()))

    def _append_channel(self, channel: WallChannel) -> None:
        device = next((device for device in self.config.devices if device.id == channel.device_id), None)
        label = channel.label or f"通道 {channel.channel_no}"
        item = QListWidgetItem(f"{device.name if device else '已移除设备'} · {label}", self.selected)
        item.setData(Qt.ItemDataRole.UserRole, channel)

    def _add_channel(self, item: QListWidgetItem) -> None:
        channel = item.data(Qt.ItemDataRole.UserRole)
        if all((saved.device_id, saved.channel_no) != (channel.device_id, channel.channel_no)
               for saved in self._ordered_channels()):
            self._append_channel(channel)

    def _add_selected(self) -> None:
        for item in sorted(self.available.selectedItems(), key=self.available.row):
            self._add_channel(item)

    def _remove_selected(self) -> None:
        rows = sorted((self.selected.row(item) for item in self.selected.selectedItems()), reverse=True)
        for row in rows:
            self.selected.takeItem(row)

    def _save(self) -> None:
        name = self.name.text().strip()
        channels = self._ordered_channels()
        password = self.password.text()
        others = [layout for layout in self.config.wall_layouts if layout != self.wall]
        if not name or not channels:
            message = "请填写大屏名称，并添加至少一个通道。"
        elif name.casefold() in {"管理员", *(layout.name.casefold() for layout in others)}:
            message = "该名称已使用，请填写其他大屏名称。"
        else:
            if self.wall is None:
                error = wall_password_error(
                    password, self.confirm.text(),
                    [self.config.manage_password, *(wall.password_hash for wall in others)],
                )
                if error:
                    QMessageBox.warning(self, "大屏设置", error)
                    return
            self.result_layout = WallLayout(
                self.wall.id if self.wall else uuid4().hex,
                name, self.wall.password_hash if self.wall else hash_password(password),
                channels, self.grid_size.currentData(),
            )
            self.accept()
            return
        QMessageBox.warning(self, "大屏设置", message)


class WallManagerDialog(QDialog):
    def __init__(self, config: AppConfig, store: ConfigStore, manager: DeviceManager, parent=None):
        super().__init__(parent)
        self.config = config
        self.store = store
        self.manager = manager
        self.setWindowTitle("大屏管理")
        self.resize(480, 360)
        layout = QVBoxLayout(self)
        self.list = QListWidget()
        layout.addWidget(self.list)
        self.list.itemDoubleClicked.connect(self._edit_current)
        row = QHBoxLayout()
        self.edit_button = QPushButton("编辑")
        self.delete_button = QPushButton("删除")
        self.view_button = QPushButton("预览大屏")
        for button, handler in (
            (QPushButton("新建大屏"), self._new), (self.edit_button, self._edit_current),
            (self.delete_button, self._delete), (self.view_button, self._preview),
        ):
            button.clicked.connect(handler)
            row.addWidget(button)
        layout.addLayout(row)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self.list.currentItemChanged.connect(self._update_buttons)
        self._refresh()

    def _refresh(self, wall_id: str = "") -> None:
        self.list.clear()
        for wall in self.config.wall_layouts:
            item = QListWidgetItem(f"{wall.name} · {len(wall.channels)} 路", self.list)
            item.setData(Qt.ItemDataRole.UserRole, wall)
            if wall.id == wall_id:
                self.list.setCurrentItem(item)
        if self.list.currentRow() < 0:
            self.list.setCurrentRow(0)
        self._update_buttons()

    def _current(self) -> WallLayout | None:
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _update_buttons(self, *_args) -> None:
        for button in (self.edit_button, self.delete_button, self.view_button):
            button.setEnabled(self._current() is not None)

    def _commit(self, walls: list[WallLayout], wall_id: str = "") -> None:
        first_wall = bool(walls and not self.config.wall_layouts)
        enabled = self.config.wall_access_enabled or (first_wall and bool(self.config.manage_password))
        next_config = replace(self.config, wall_layouts=walls, wall_access_enabled=enabled)
        try:
            self.store.save(next_config)
        except OSError as exc:
            QMessageBox.warning(self, "保存大屏失败", str(exc))
            return
        self.config.wall_layouts = walls
        self.config.wall_access_enabled = enabled
        self._refresh(wall_id)

    def _new(self) -> None:
        self._edit(None)

    def _edit_current(self) -> None:
        if (wall := self._current()) is not None:
            self._edit(wall)

    def _edit(self, wall: WallLayout | None) -> None:
        dialog = WallEditor(self.config, self.manager, wall, self)
        if dialog.exec() and (updated := dialog.result_layout) is not None:
            walls = [updated if item == wall else item for item in self.config.wall_layouts]
            if wall is None:
                walls.append(updated)
            self._commit(walls, updated.id)
        dialog.deleteLater()

    def _delete(self) -> None:
        wall = self._current()
        if wall and QMessageBox.question(self, "删除大屏", f"确定删除“{wall.name}”及其查看密码？") == QMessageBox.StandardButton.Yes:
            self._commit([item for item in self.config.wall_layouts if item.id != wall.id])

    def _preview(self) -> None:
        if (wall := self._current()) is not None:
            preview = WallWindow(self.manager.sdk, self.config, wall, parent=self)
            preview.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            preview.setWindowModality(Qt.WindowModality.WindowModal)
            preview.show()
