from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout,
)

from app.config import DeviceConfig
from app.hcnetsdk import ChannelInfo


class ChannelOrderDialog(QDialog):
    def __init__(self, device: DeviceConfig, channels: list[ChannelInfo], parent=None):
        super().__init__(parent)
        self.setWindowTitle("实时通道排序")
        self.resize(470, 510)
        self._device = device
        self._channels = channels
        self._initial = tuple(channel.channel_no for channel in device.ordered_channels(channels))
        self._reset = False

        layout = QVBoxLayout(self)
        hint = QLabel("拖动通道或使用上移、下移。列表第一路显示在第一个格子，后续按顺序填入。")
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        layout.addWidget(hint)
        row = QHBoxLayout()
        self.channels = QListWidget()
        self.channels.setAccessibleName("实时通道顺序")
        self.channels.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.channels.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.channels.setSpacing(2)
        self.channels.setUniformItemSizes(True)
        row.addWidget(self.channels, 1)

        moves = QVBoxLayout()
        self.up = QPushButton("上移")
        self.down = QPushButton("下移")
        self.up.clicked.connect(lambda: self._move(-1))
        self.down.clicked.connect(lambda: self._move(1))
        moves.addWidget(self.up)
        moves.addWidget(self.down)
        moves.addStretch()
        row.addLayout(moves)
        layout.addLayout(row, 1)

        buttons = QDialogButtonBox()
        save = buttons.addButton("保存顺序", QDialogButtonBox.ButtonRole.AcceptRole)
        save.setProperty("accent", True)
        reset = buttons.addButton("恢复默认顺序", QDialogButtonBox.ButtonRole.ResetRole)
        reset.clicked.connect(self._restore_default)
        buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.channels.currentRowChanged.connect(self._update_buttons)
        self.channels.model().rowsMoved.connect(self._update_buttons)
        self._populate(device.ordered_channels(channels))

    def _populate(self, channels: list[ChannelInfo]) -> None:
        self.channels.clear()
        row_height = max(30, self.channels.fontMetrics().height() + 10)
        for channel in channels:
            label = f"{self._device.channel_label(channel)} · 通道 {channel.display_index}"
            if not channel.online:
                label += " · 离线"
            item = QListWidgetItem(label, self.channels)
            item.setSizeHint(QSize(0, row_height))
            item.setData(Qt.ItemDataRole.UserRole, channel.channel_no)
        self.channels.setCurrentRow(0)
        self._update_buttons()

    def _move(self, offset: int) -> None:
        row = self.channels.currentRow()
        target = row + offset
        if row >= 0 and 0 <= target < self.channels.count():
            self.channels.insertItem(target, self.channels.takeItem(row))
            self.channels.setCurrentRow(target)
            self._update_buttons()

    def _update_buttons(self, *_args) -> None:
        row = self.channels.currentRow()
        self.up.setEnabled(row > 0)
        self.down.setEnabled(0 <= row < self.channels.count() - 1)

    def _restore_default(self) -> None:
        self._reset = True
        self._populate(self._channels)

    def channel_order(self) -> tuple[int, ...]:
        numbers = tuple(self.channels.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.channels.count()))
        if self._reset and numbers == tuple(channel.channel_no for channel in self._channels):
            return ()
        if not self._reset and numbers == self._initial:
            return self._device.channel_order
        return (*numbers, *(number for number in self._device.channel_order if number not in numbers))
