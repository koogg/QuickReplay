from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from app.config import DeviceConfig
from app.device_manager import DeviceClockReading, DeviceManager


class DeviceTimeDialog(QDialog):
    def __init__(self, manager: DeviceManager, device: DeviceConfig, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.device = device
        self._pending = False
        self.setWindowTitle(f"同步时间 · {device.name}")
        self.setMinimumWidth(450)

        root = QVBoxLayout(self)
        form = QFormLayout()
        self.computer_time = QLabel("—")
        self.device_time = QLabel("—")
        self.offset = QLabel("—")
        form.addRow("读取时的电脑时间", self.computer_time)
        form.addRow("录像机时间", self.device_time)
        form.addRow("时差", self.offset)
        root.addLayout(form)

        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        buttons = QHBoxLayout()
        self.read_button = QPushButton("读取时间")
        self.read_button.setAutoDefault(False)
        self.read_button.clicked.connect(self._read_clock)
        self.sync_button = QPushButton("同步到电脑时间")
        self.sync_button.setProperty("accent", True)
        self.sync_button.setAutoDefault(False)
        self.sync_button.clicked.connect(self._confirm_sync)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.reject)
        buttons.addWidget(self.read_button)
        buttons.addStretch()
        buttons.addWidget(self.sync_button)
        buttons.addWidget(close_button)
        root.addLayout(buttons)

        self.manager.clock_finished.connect(self._on_clock_finished)
        self.manager.device_updated.connect(self._on_device_updated)
        self._update_buttons()
        QTimer.singleShot(0, self, self._read_clock)

    def _read_clock(self) -> None:
        self._request_clock(synchronize=False)

    def _confirm_sync(self) -> None:
        answer = QMessageBox.question(
            self, "确认同步时间",
            f"将「{self.device.name}」的时间设置为本机 Windows 当前时间？"
            "\n请确认录像机与电脑使用相同的时区。时间跳变可能影响按时间检索录像。",
            defaultButton=QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._request_clock(synchronize=True)

    def _request_clock(self, *, synchronize: bool) -> None:
        if self._pending:
            return
        try:
            self.manager.request_device_clock(self.device.id, synchronize=synchronize)
        except RuntimeError as exc:
            self.status.setText(str(exc))
            return
        self._pending = True
        self.status.setText("正在同步并回读时间…" if synchronize else "正在读取设备时间…")
        self._update_buttons()

    def _on_device_updated(self, device_id: str) -> None:
        if device_id == self.device.id:
            self._update_buttons()

    def _update_buttons(self) -> None:
        available = not self._pending and self.manager.get_session(self.device.id).status == "online"
        self.read_button.setEnabled(available)
        self.sync_button.setEnabled(available)

    def _on_clock_finished(
        self, device_id: str, synchronized: bool, reading: DeviceClockReading | None, error: str,
    ) -> None:
        if device_id != self.device.id or not self._pending:
            return
        self._pending = False
        self._update_buttons()
        if reading is None:
            self.computer_time.setText("—")
            self.device_time.setText("—")
            self.offset.setText("—")
            self.status.setText(f"同步未确认 · {error}" if synchronized else f"读取失败 · {error}")
            return
        self.computer_time.setText(reading.computer_time.strftime("%Y-%m-%d %H:%M:%S (%z)"))
        self.device_time.setText(reading.device_time.strftime("%Y-%m-%d %H:%M:%S"))
        delta = reading.offset_seconds
        self.offset.setText(f"{'快' if delta > 0 else '慢'} {abs(delta)} 秒" if delta else "0 秒")
        if not synchronized:
            self.status.clear()
        elif reading.in_sync:
            self.status.setText("同步完成，已回读确认。")
        else:
            self.status.setText("设备已接受校时命令，但回读时差仍超过 3 秒。")
