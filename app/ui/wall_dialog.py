from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QIODevice, QSaveFile, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from app.config import AUTO_STREAM, GRID_SIZES, AppConfig, ConfigStore, WallChannel, WallLayout
from app.device_manager import DeviceManager
from app.layouts import Layout
from app.ui.layout_editor import grid_choices
from app.security import MIN_WALL_PASSWORD_LENGTH, hash_password, wall_password_error
from app.ui.wall_window import WallWindow


class WallEditor(QDialog):
    def __init__(self, config: AppConfig, manager: DeviceManager, wall: WallLayout | None, parent=None, *, template: WallLayout | None = None, kind="wall"):
        super().__init__(parent)
        self.config = config
        self.manager = manager
        self.wall = wall
        self.kind = kind
        self.noun = {"wall": "大屏", "views": "画面方案", "favorites": "收藏组"}[kind]
        self.result_layout = None
        self.devices = {device.id: device for device in config.devices if device.enabled}
        source_wall = wall or template
        importing = template is not None and not template.id
        self.setWindowTitle("导入大屏模板" if importing else "编辑大屏" if wall else "复制大屏" if template else "新建大屏")
        if kind != "wall":
            self.setWindowTitle(("编辑" if wall else "新建") + self.noun)
        self.resize(850, 630)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(source_wall.name if source_wall else "")
        if importing:
            layout.addWidget(QLabel("仅按本机已启用设备的 ID 匹配，未匹配的位置保留为空位。请核对通道并设置新密码。"))
        elif template:
            self.name.setText(f"{template.name} 副本")
        self.source_view = QComboBox()
        self.source_view.addItem("独立配置", "")
        if kind == "wall":
            for view in config.views:
                self.source_view.addItem(f"引用方案 · {view.name}", view.id)
            form.addRow("画面来源", self.source_view)
            self.source_view.setToolTip("关联时同步通道和布局，重新打开大屏生效。选择独立配置可解除关联并保留当前画面。")
        self.grid_size = QComboBox()
        choice = (source_wall.layout or source_wall.grid_size) if source_wall else 0
        grid_choices(self.grid_size, config.layouts, choice, automatic=True)
        self.grid_size.setMaximumWidth(350)
        self.password = QLineEdit(self)
        self.confirm = QLineEdit(self)
        for field in (self.password, self.confirm):
            field.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow(self.noun + "名称", self.name)
        display = QHBoxLayout()
        display.addWidget(self.grid_size, 1)
        self.stream = QComboBox()
        for value, label in ((-1, "跟随全局码流"), (0, "主码流"), (1, "子码流"), (AUTO_STREAM, "自动码流")):
            self.stream.addItem(label, value)
        self.stream.setCurrentIndex(self.stream.findData(source_wall.stream_type if source_wall else -1))
        display.addWidget(self.stream, 1)
        form.addRow("分屏与码流", display)
        rotation = QHBoxLayout()
        self.rotate = QCheckBox("多页时自动轮巡")
        self.interval = QSpinBox()
        self.interval.setRange(5, 3600)
        self.interval.setSuffix(" 秒")
        seconds = source_wall.rotation_seconds if source_wall else 0
        self.interval.setValue(seconds or 30)
        self.rotate.setChecked(bool(seconds))
        self.interval.setEnabled(bool(seconds))
        self.rotate.toggled.connect(self.interval.setEnabled)
        rotation.addWidget(self.rotate)
        rotation.addWidget(self.interval)
        self.fullscreen = QCheckBox("观看登录后全屏")
        self.fullscreen.setChecked(bool(source_wall and source_wall.start_fullscreen))
        rotation.addWidget(self.fullscreen)
        rotation.addStretch()
        form.addRow("翻页间隔", rotation)
        if kind != "wall":
            self.password.hide()
            self.confirm.hide()
            form.setRowVisible(rotation, False)
            if kind == "favorites":
                form.setRowVisible(display, False)
        elif config.account_mode:
            self.password.hide()
            self.confirm.hide()
            form.addRow(QLabel("此大屏通过查看账号授权，新增通道不会自动授权。"))
        elif wall is None:
            self.password.setPlaceholderText(f"至少 {MIN_WALL_PASSWORD_LENGTH} 个字符")
            form.addRow("初始查看密码", self.password)
            form.addRow("确认密码", self.confirm)
        else:
            self.password.hide()
            self.confirm.hide()
            form.addRow(QLabel("查看密码可在“大屏管理”中重设。"))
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
        self.search.setPlaceholderText("搜索通道号、名称或备注")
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
        if source_wall:
            for channel in source_wall.positions:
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
        if kind == "wall":
            self.source_view.currentIndexChanged.connect(self._source_changed)
            if template and template in config.views:
                self.stream.setCurrentIndex(0)
                self.source_view.setCurrentIndex(self.source_view.findData(template.id))
            elif source_wall and source_wall.source_view:
                self.source_view.setCurrentIndex(self.source_view.findData(source_wall.source_view))
        self._update_actions()
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _source_changed(self):
        key = self.source_view.currentData()
        self.channel_area.setEnabled(not key)
        self.grid_size.setEnabled(not key)
        self.stream.setItemText(0, "跟随方案码流" if key else "跟随全局码流")
        if key:
            view = self.config.collection(key)
            self.selected.clear()
            self.grid_size.setCurrentIndex(self.grid_size.findData(view.layout or view.grid_size))
            for ref in view.positions:
                self._append_channel(ref)
        self._update_actions()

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
            label = device.channel_label(channel)
            item = QListWidgetItem(label if channel.online else f"{label}（离线）", self.available)
            item.setData(Qt.ItemDataRole.UserRole, WallChannel(device.id, channel.channel_no, label))
            item.setToolTip(f"通道 {channel.display_index} · SDK {channel.channel_no} · {channel.name} · {label}")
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
                label = device.channel_label(live)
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
        password = self.password.text()
        layouts = self.config.wall_layouts if self.kind == "wall" else getattr(self.config, self.kind)
        others = [layout for layout in layouts if layout.id != getattr(self.wall, "id", None)]
        if not name or (not channels and self.kind != "favorites"):
            message = "请填写名称，并添加通道。"
        elif name.casefold() in {"管理员", *(layout.name.casefold() for layout in others)}:
            message = "该名称已使用，请填写其他名称。"
        else:
            if self.kind == "wall" and self.wall is None and not self.config.account_mode:
                error = wall_password_error(
                    password, self.confirm.text(),
                    [self.config.manage_password, *(wall.password_hash for wall in others)],
                )
                if error:
                    QMessageBox.warning(self, "大屏设置", error)
                    return
            choice = self.grid_size.currentData()
            layout = choice if isinstance(choice, Layout) else None
            self.result_layout = WallLayout(
                self.wall.id if self.wall else uuid4().hex,
                name, (self.wall.password_hash if self.wall else hash_password(password))
                if self.kind == "wall" and not self.config.account_mode else "",
                channels, 0 if layout else choice, self.stream.currentData(),
                self.interval.value() if self.rotate.isChecked() else 0,
                tuple(i for i, ref in enumerate(self._positions()) if ref is None), self.fullscreen.isChecked(), layout,
                source_view=self.source_view.currentData(),
            )
            self.accept()
            return
        QMessageBox.warning(self, self.noun, message)


class WallManagerDialog(QDialog):
    def __init__(self, config: AppConfig, store: ConfigStore | None, manager: DeviceManager, parent=None):
        super().__init__(parent)
        self.config = config
        self.store = store
        self.manager = manager
        self.setWindowTitle("大屏管理")
        self.resize(660, 400)
        layout = QVBoxLayout(self)
        if store is None:
            layout.addWidget(QLabel("当前正在编辑草稿，关闭后请在大屏管理中保存。"))
        self.status = QLabel()
        layout.addWidget(self.status)
        self.list = QListWidget()
        layout.addWidget(self.list)
        self.list.itemDoubleClicked.connect(self._edit_current)
        row = QHBoxLayout()
        create = QPushButton("新建大屏")
        create.setProperty("accent", True)
        self.edit_button = QPushButton("编辑")
        self.copy_button = QPushButton("复制布局")
        self.delete_button = QPushButton("删除")
        self.view_button = QPushButton("预览大屏")
        for button, handler in (
            (create, self._new), (self.edit_button, self._edit_current),
            (self.copy_button, self._copy), (self.delete_button, self._delete), (self.view_button, self._preview),
        ):
            button.clicked.connect(handler)
            row.addWidget(button)
        layout.addLayout(row)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        files = QHBoxLayout()
        self.export_button = QPushButton("导出模板")
        self.export_button.setToolTip("明文保存布局名称、设备 ID、通道号和显示选项，不含密码及通道备注。")
        self.export_button.clicked.connect(self._export_template)
        load = QPushButton("导入模板")
        load.clicked.connect(self._import_template)
        files.addWidget(load)
        files.addWidget(self.export_button)
        files.addStretch()
        files.addWidget(close)
        layout.addLayout(files)
        self.list.currentItemChanged.connect(self._update_buttons)
        self._refresh()

    def _refresh(self, wall_id: str = "") -> None:
        self.list.clear()
        login = "已启用大屏密码登录" if self.config.wall_access_enabled else "未启用大屏密码登录"
        if self.config.account_mode:
            login = "独立账号登录 · 请在大屏管理中分配通道"
        elif self.config.wall_access_enabled and not self.config.wall_layouts:
            login = "仅管理员可登录，可在软件设置中恢复普通登录"
        self.status.setText(f"{len(self.config.wall_layouts)} 个大屏 · {login}")
        enabled = {dev.id for dev in self.config.devices if dev.enabled}
        for wall in self.config.wall_layouts:
            stream = {-1: "跟随全局", 0: "主码流", 1: "子码流", AUTO_STREAM: "自动码流"}[wall.stream_type]
            text = f"{wall.name} · {len(wall.channels)} 路 · {wall.page_size} 画面 · {wall.page_count} 页 · {stream}"
            if wall.source_view:
                source = self.config.collection(wall.source_view)
                text += f" · 引用「{source.name}」" if source else " · 方案不可用"
                if wall.stream_type == -1:
                    text = text.replace("· 跟随全局", "· 跟随方案")
            if wall.empty_slots:
                text += f" · {len(wall.empty_slots)} 空位"
            if wall.start_fullscreen:
                text += " · 全屏"
            if wall.rotation_seconds and wall.page_count > 1:
                text += f" · 轮巡 {wall.rotation_seconds} 秒"
            missing = sum(ref.device_id not in enabled for ref in wall.channels)
            if missing:
                text += f" · {missing} 路设备停用或缺失"
            item = QListWidgetItem(text, self.list)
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
        for button in (self.edit_button, self.copy_button, self.delete_button, self.view_button, self.export_button):
            button.setEnabled(self._current() is not None)

    def _commit(self, walls: list[WallLayout], wall_id: str = "") -> None:
        from app.config import prune_grants
        users = prune_grants(self.config.viewers, walls, self.config.devices)
        if self.store is not None:
            next_config = replace(self.config, wall_layouts=walls, viewers=users)
            try:
                self.store.save(next_config)
            except OSError as exc:
                QMessageBox.warning(self, "保存大屏失败", str(exc))
                return
        self.config.wall_layouts = walls
        self.config.viewers = users
        self._refresh(wall_id)

    def _export_template(self) -> None:
        wall = self._current()
        if not wall:
            return
        picker = QFileDialog(self, "导出明文大屏模板", "layout.qrwall", "大屏模板 (*.qrwall)")
        picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        picker.setDefaultSuffix("qrwall")
        if not picker.exec():
            return
        path = picker.selectedFiles()[0]
        if Path(path).suffix.lower() != ".qrwall":
            QMessageBox.warning(self, "导出模板", "请使用 .qrwall 扩展名。")
            return
        output = QSaveFile(path)
        data = wall.template_bytes()
        if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data) or not output.commit():
            QMessageBox.warning(self, "导出模板失败", output.errorString())

    def _import_template(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入大屏模板", "", "大屏模板 (*.qrwall)")
        if not path:
            return
        try:
            draft = WallLayout.read_template(Path(path), {dev.id for dev in self.config.devices if dev.enabled})
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "导入模板失败", str(exc))
            return
        self._edit(None, template=draft)

    def _new(self) -> None:
        self._edit(None)

    def _edit_current(self) -> None:
        if (wall := self._current()) is not None:
            self._edit(wall)

    def _copy(self) -> None:
        if (wall := self._current()) is not None:
            self._edit(None, template=wall)

    def _edit(self, wall: WallLayout | None, *, template=None) -> None:
        dialog = WallEditor(self.config, self.manager, wall, self, template=template)
        if dialog.exec() and (updated := dialog.result_layout) is not None:
            walls = [updated if item == wall else item for item in self.config.wall_layouts]
            if wall is None:
                walls.append(updated)
            self._commit(walls, updated.id)
        dialog.deleteLater()

    def _delete(self) -> None:
        wall = self._current()
        if wall is None:
            return
        message = f"确定删除“{wall.name}”及其查看权限？"
        if len(self.config.wall_layouts) == 1 and self.config.wall_access_enabled and not self.config.account_mode:
            message += "\n删除后仍需使用管理密码登录。可在软件设置中关闭大屏密码登录。"
        if QMessageBox.question(self, "删除大屏", message, defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._commit([item for item in self.config.wall_layouts if item.id != wall.id])

    def _preview(self) -> None:
        if (wall := self._current()) is not None:
            preview = WallWindow(self.manager.sdk, self.config, wall, parent=self, admin_manager=self.manager)
            preview.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            preview.setWindowModality(Qt.WindowModality.WindowModal)
            preview.show()
