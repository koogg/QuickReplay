from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from app.config import AUTO_STREAM, GRID_SIZES, AppConfig, WallChannel, WallLayout
from app.device_manager import DeviceManager
from app.layouts import Layout
from app.ui.layout_editor import grid_choices


class ViewEditor(QDialog):
    def __init__(self, config: AppConfig, manager: DeviceManager, view: WallLayout | None, parent=None, *, template: WallLayout | None = None, kind="views", personal=False):
        super().__init__(parent)
        self.config = config
        self.manager = manager
        self.view = view
        self.kind = kind
        self.personal = personal
        self.noun = {"views": "画面方案", "favorites": "收藏组"}[kind]
        self.result_layout = None
        self.devices = {device.id: device for device in config.devices if device.enabled}
        source_view = view or template
        importing = template is not None and not template.id
        self.setWindowTitle("导入画面方案模板" if importing else ("编辑" if view else "新建") + self.noun)
        self.resize(850, 630)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(source_view.name if source_view else "")
        if importing:
            layout.addWidget(QLabel("仅按本机已启用设备的 ID 匹配，未匹配的位置保留为空位。请核对通道并为账号分配权限。"))
        elif template:
            self.name.setText(f"{template.name} 副本")
        self.grid_size = QComboBox()
        choice = (source_view.layout or source_view.grid_size) if source_view else 0
        grid_choices(self.grid_size, config.layouts, choice, automatic=True)
        self.grid_size.setMaximumWidth(350)
        if personal:
            self.setWindowTitle("保存我的画面")
            form.addRow(QLabel("仅保存在本机，替换本账号的个人画面，下次登录自动打开。"))
        else:
            form.addRow(self.noun + "名称", self.name)
        display = QHBoxLayout()
        display.addWidget(self.grid_size, 1)
        self.stream = QComboBox()
        for value, label in ((-1, "跟随全局码流"), (0, "主码流"), (1, "子码流"), (AUTO_STREAM, "自动码流")):
            self.stream.addItem(label, value)
        self.stream.setCurrentIndex(self.stream.findData(source_view.stream_type if source_view else -1))
        display.addWidget(self.stream, 1)
        form.addRow("分屏与码流", display)
        rotation = QHBoxLayout()
        self.rotate = QCheckBox("多页时自动轮巡")
        self.interval = QSpinBox()
        self.interval.setRange(5, 3600)
        self.interval.setSuffix(" 秒")
        seconds = source_view.rotation_seconds if source_view else 0
        self.interval.setValue(seconds or 30)
        self.rotate.setChecked(bool(seconds))
        self.interval.setEnabled(bool(seconds))
        self.rotate.toggled.connect(self.interval.setEnabled)
        rotation.addWidget(self.rotate)
        rotation.addWidget(self.interval)
        self.fullscreen = QCheckBox("打开方案时全屏")
        self.fullscreen.setChecked(bool(source_view and source_view.start_fullscreen))
        rotation.addWidget(self.fullscreen)
        rotation.addStretch()
        form.addRow("翻页间隔", rotation)
        if kind == "favorites":
            form.setRowVisible(rotation, False)
            form.setRowVisible(display, False)
        layout.addLayout(form)

        columns = QHBoxLayout()
        source = QVBoxLayout()
        source.addWidget(QLabel("录像机通道"))
        device_row = QHBoxLayout()
        self.device_combo = QComboBox()
        for device in self.devices.values():
            self.device_combo.addItem(device.display_name, device.id)
            self.device_combo.setItemData(self.device_combo.count() - 1, device.host, Qt.ItemDataRole.ToolTipRole)
        device_row.addWidget(self.device_combo, 1)
        self.connect_button = QPushButton("连接录像机")
        self.connect_button.clicked.connect(self._connect_device)
        device_row.addWidget(self.connect_button)
        source.addLayout(device_row)
        self.source_status = QLabel()
        source.addWidget(self.source_status)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索通道号、名称")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter_channels)
        self.search.returnPressed.connect(self._add_selected)
        source.addWidget(self.search)
        self.available = QListWidget()
        self.available.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.available.itemDoubleClicked.connect(self._add_channel)
        source.addWidget(self.available, 1)
        add_button = QPushButton("添加所选通道")
        add_button.clicked.connect(self._add_selected)
        actions = QHBoxLayout()
        actions.addWidget(add_button)
        self.replace_button = QPushButton("替换右侧所选位置")
        self.replace_button.clicked.connect(self._replace_selected)
        actions.addWidget(self.replace_button)
        source.addLayout(actions)
        columns.addLayout(source, 1)

        target = QVBoxLayout()
        self.summary = QLabel()
        target.addWidget(self.summary)
        self.selected = QListWidget()
        self.selected.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.selected.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.selected.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        target.addWidget(self.selected, 1)
        tools = QHBoxLayout()
        blank = QPushButton("添加空位")
        blank.setVisible(kind != "favorites")
        blank.setToolTip("空位可拖动排序，之后可选中并替换为通道。")
        blank.clicked.connect(lambda: self._append_channel(None))
        remove_button = QPushButton("移除所选位置")
        remove_button.clicked.connect(self._remove_selected)
        tools.addWidget(blank)
        tools.addWidget(remove_button)
        target.addLayout(tools)
        columns.addLayout(target, 1)
        self.channel_area = QWidget()
        self.channel_area.setLayout(columns)
        layout.addWidget(self.channel_area, 1)
        self.selected.itemSelectionChanged.connect(self._update_actions)
        self.available.itemSelectionChanged.connect(self._update_actions)
        self.grid_size.currentIndexChanged.connect(self._update_actions)
        if source_view:
            for channel in source_view.positions:
                self._append_channel(channel)

        buttons = QDialogButtonBox()
        buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole).setProperty("accent", True)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.device_combo.currentIndexChanged.connect(self._show_channels)
        self.manager.device_updated.connect(self._on_device_updated)
        self._show_channels()
        self._update_actions()
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _update_actions(self, *_args) -> None:
        count = self.selected.count()
        choice = self.grid_size.currentData()
        size = len(choice.cells) if isinstance(choice, Layout) else choice or GRID_SIZES[-1]
        self.summary.setText(f"{self.noun} · {count} 格 · {(count + size - 1) // size} 页（拖动排序）")
        self.replace_button.setEnabled(len(self.available.selectedItems()) == len(self.selected.selectedItems()) == 1)

    def _filter_channels(self) -> None:
        text = self.search.text().strip().casefold()
        for row in range(self.available.count()):
            item = self.available.item(row)
            hidden = text not in item.toolTip().casefold()
            if hidden:
                item.setSelected(False)
            item.setHidden(hidden)
        self._update_actions()

    def _replace_selected(self) -> None:
        incoming, outgoing = self.available.selectedItems(), self.selected.selectedItems()
        if len(incoming) != 1 or len(outgoing) != 1:
            return
        channel = incoming[0].data(Qt.ItemDataRole.UserRole)
        index = self.selected.row(outgoing[0])
        if any(ref and i != index and (ref.device_id, ref.channel_no) == (channel.device_id, channel.channel_no)
               for i, ref in enumerate(self._positions())):
            QMessageBox.warning(self, "替换通道", "该通道已在列表中，请拖动已有通道调整位置。")
            return
        self._set_channel(outgoing[0], channel)

    def _on_device_updated(self, device_id: str) -> None:
        if device_id == self.device_combo.currentData():
            self._show_channels()
        for row in range(self.selected.count()):
            item = self.selected.item(row)
            ref = item.data(Qt.ItemDataRole.UserRole)
            if ref and ref.device_id == device_id:
                self._set_channel(item, ref)

    def _connect_device(self) -> None:
        device = self.devices.get(self.device_combo.currentData())
        if device is not None:
            self.manager.connect_device(device)

    def _show_channels(self) -> None:
        selected = {item.data(Qt.ItemDataRole.UserRole).channel_no for item in self.available.selectedItems()
                    if item.data(Qt.ItemDataRole.UserRole).device_id == self.device_combo.currentData()}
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
            label = channel.name
            item = QListWidgetItem(label if channel.online else f"{label}（离线）", self.available)
            item.setData(Qt.ItemDataRole.UserRole, WallChannel(device.id, channel.channel_no, label))
            item.setToolTip(f"通道 {channel.display_index} · SDK {channel.channel_no} · {label}")
            item.setSelected(channel.channel_no in selected)
        self._filter_channels()

    def _positions(self) -> tuple[WallChannel | None, ...]:
        return tuple(self.selected.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.selected.count()))

    def _ordered_channels(self) -> tuple[WallChannel, ...]:
        return tuple(ref for ref in self._positions() if ref is not None)

    def _append_channel(self, channel: WallChannel | None) -> None:
        self._set_channel(QListWidgetItem(self.selected), channel)
        self._update_actions()

    def _set_channel(self, item: QListWidgetItem, channel: WallChannel | None) -> None:
        if channel is None:
            item.setText("预留空位")
            return
        device = next((device for device in self.config.devices if device.id == channel.device_id), None)
        label = channel.label or f"通道 {channel.channel_no}"
        name = device.display_name if device else "已移除设备"
        if device and not device.enabled:
            name += "（已停用）"
        if device:
            session = self.manager.get_session(device.id)
            live = next((ch for ch in session.channels if ch.channel_no == channel.channel_no), None)
            if live:
                label = live.name
                channel = replace(channel, label=label)
        item.setText(f"{name} · {label}")
        item.setToolTip(f"{name} · SDK {channel.channel_no} · {label}")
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
        self._update_actions()

    def _save(self) -> None:
        name = self.name.text().strip()
        channels = self._ordered_channels()
        layouts = getattr(self.config, self.kind)
        others = [layout for layout in layouts if layout.id != getattr(self.view, "id", None)]
        if not name or (not channels and self.kind != "favorites"):
            message = "请填写名称，并添加通道。"
        elif not self.personal and name.casefold() in {"管理员", *(layout.name.casefold() for layout in others)}:
            message = "该名称已使用，请填写其他名称。"
        else:
            choice = self.grid_size.currentData()
            layout = choice if isinstance(choice, Layout) else None
            self.result_layout = WallLayout(
                self.view.id if self.view else uuid4().hex,
                name, "",
                channels, 0 if layout else choice, self.stream.currentData(),
                self.interval.value() if self.rotate.isChecked() else 0,
                tuple(i for i, ref in enumerate(self._positions()) if ref is None), self.fullscreen.isChecked(), layout,
            )
            self.accept()
            return
        QMessageBox.warning(self, self.noun, message)
