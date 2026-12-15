from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout,
)

from app.config import WallChannel


class ChannelPicker(QDialog):
    """Choose by device identity, even if labels and channel numbers coincide."""

    def __init__(self, devices, manager, parent, *, limit=1, selected=(), delegate=None, candidates=None):
        super().__init__(parent)
        self.manager = manager
        self.devices = {d.id: d for d in devices if d.enabled}
        self.limit = limit
        self._pending_selection = set(selected)
        self.candidates = set(candidates) if candidates is not None else None
        self.setWindowTitle("选择回放通道" if limit > 1 else "添加或替换通道")
        self.resize(590, 530)
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.device = QComboBox()
        self.device.addItem("全部录像机", "")
        for d in self.devices.values():
            self.device.addItem(d.display_name, d.id)
            self.device.setItemData(self.device.count() - 1, d.host, Qt.ItemDataRole.ToolTipRole)
        row.addWidget(self.device, 1)
        connect = QPushButton("连接所选录像机")
        connect.clicked.connect(self.connect_selected)
        row.addWidget(connect)
        layout.addLayout(row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索录像机、通道号、名称或备注")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.setUniformItemSizes(True)
        self.list.setMouseTracking(True)
        if delegate:
            self.list.setItemDelegate(delegate(self.list))
        layout.addWidget(self.list, 1)
        self.status = QLabel()
        layout.addWidget(self.status)
        buttons = QDialogButtonBox()
        self.ok = buttons.addButton("开始回放" if limit > 1 else "添加", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.device.currentIndexChanged.connect(self.filter)
        self.search.textChanged.connect(self.filter)
        self.list.itemChanged.connect(self.update_count)
        self.list.currentRowChanged.connect(self.update_count)
        if limit == 1:
            self.list.itemDoubleClicked.connect(self.accept)
        manager.device_updated.connect(self.refresh)
        self.refresh()

    def connect_selected(self):
        for key, dev in self.devices.items():
            if self.device.currentData() in ("", key) and self.manager.get_session(key).status in ("offline", "error"):
                self.manager.connect_device(dev)

    def selected(self):
        if self.limit == 1:
            item = self.list.currentItem()
            return [item.data(Qt.ItemDataRole.UserRole)] if item and not item.isHidden() else []
        return [item.data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())
                if (item := self.list.item(i)).checkState() == Qt.CheckState.Checked]

    def refresh(self, *_args):
        if self.limit > 1:
            self._pending_selection.update((r.device_id, r.channel_no) for r in self.selected())
        keys = self._pending_selection.copy() if self.limit > 1 else {
            (r.device_id, r.channel_no) for r in self.selected()
        }
        self.list.blockSignals(True)
        self.list.clear()
        for d in self.devices.values():
            sess = self.manager.get_session(d.id)
            for ch in d.ordered_channels(sess.channels):
                if self.candidates is not None and (d.id, ch.channel_no) not in self.candidates:
                    continue
                ref = WallChannel(d.id, ch.channel_no, d.channel_label(ch))
                text = f"{d.display_name} · {ref.label} · 通道 {ch.display_index}" + ("" if ch.online else " · 离线")
                item = QListWidgetItem(text, self.list)
                item.setToolTip(f"{text} · {d.host} · {ch.name} · SDK {ch.channel_no}")
                item.setData(Qt.ItemDataRole.UserRole, ref)
                checked = (d.id, ch.channel_no) in keys
                if self.limit > 1:
                    self._pending_selection.discard((d.id, ch.channel_no))
                    item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                elif checked:
                    self.list.setCurrentItem(item)
        self.list.blockSignals(False)
        self.filter()

    def filter(self):
        query = self.search.text().strip().casefold()
        key = self.device.currentData()
        for i in range(self.list.count()):
            item = self.list.item(i)
            ref = item.data(Qt.ItemDataRole.UserRole)
            item.setHidden((bool(key) and key != ref.device_id) or query not in item.toolTip().casefold())
        self.update_count()

    def update_count(self):
        count = len(self.selected())
        self.ok.setEnabled(0 < count <= self.limit)
        self.status.setText(f"已选 {count} / {self.limit} 路" + ("，请减少勾选" if count > self.limit else
                            "    未列出通道时，请先连接对应录像机。"))
