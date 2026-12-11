from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout,
)

from app.config import DeviceConfig


class DeviceOrderDialog(QDialog):
    def __init__(self, devices: list[DeviceConfig], selected_id: str | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("录像机排序")
        self.resize(540, min(420, 188 + len(devices) * 34))
        self._devices = {device.id: device for device in devices}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        self.preferred = QLabel()
        self.preferred.setTextFormat(Qt.TextFormat.PlainText)
        self.preferred.setWordWrap(True)
        layout.addWidget(self.preferred)
        hint = QLabel("开启启动自动连接时，将预览列表中排在最前的启用设备。")
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)

        body = QHBoxLayout()
        self.devices = QListWidget()
        self.devices.setAccessibleName("录像机顺序")
        self.devices.setAlternatingRowColors(True)
        self.devices.setUniformItemSizes(True)
        selected_row = 0
        row_height = max(34, self.devices.fontMetrics().height() + 12)
        for row, device in enumerate(devices):
            name = device.name or device.host
            text = f"{name}  ·  {device.group}  ·  {device.host}:{device.port}"
            if not device.enabled:
                text += "  ·  已禁用"
            item = QListWidgetItem(text, self.devices)
            item.setSizeHint(QSize(0, row_height))
            item.setData(Qt.ItemDataRole.UserRole, device.id)
            item.setToolTip(text)
            if device.id == selected_id:
                selected_row = row
        body.addWidget(self.devices, 1)

        moves = QVBoxLayout()
        self.up_button = QPushButton("上移")
        self.down_button = QPushButton("下移")
        self.up_button.clicked.connect(lambda: self._move(-1))
        self.down_button.clicked.connect(lambda: self._move(1))
        moves.addWidget(self.up_button)
        moves.addWidget(self.down_button)
        moves.addStretch()
        body.addLayout(moves)
        layout.addLayout(body, 1)

        buttons = QDialogButtonBox()
        save_button = buttons.addButton("保存顺序", QDialogButtonBox.ButtonRole.AcceptRole)
        save_button.setProperty("accent", True)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.devices.currentRowChanged.connect(self._update_actions)
        self.devices.setCurrentRow(selected_row)
        self._update_actions()

    def ordered_devices(self) -> list[DeviceConfig]:
        return [
            self._devices[self.devices.item(row).data(Qt.ItemDataRole.UserRole)]
            for row in range(self.devices.count())
        ]

    def _move(self, offset: int) -> None:
        row = self.devices.currentRow()
        target = row + offset
        if row < 0 or not 0 <= target < self.devices.count():
            return
        item = self.devices.takeItem(row)
        self.devices.insertItem(target, item)
        self.devices.setCurrentRow(target)
        self.devices.scrollToItem(item)
        self._update_actions()

    def _update_actions(self) -> None:
        row = self.devices.currentRow()
        self.up_button.setEnabled(row > 0)
        self.down_button.setEnabled(0 <= row < self.devices.count() - 1)
        first = next((device for device in self.ordered_devices() if device.enabled), None)
        self.preferred.setText(f"首选录像机 · {first.name or first.host}" if first else "没有已启用的录像机")
