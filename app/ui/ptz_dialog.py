from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout,
)

from app.hcnetsdk import HikSDK
from app.ui.icons import icon


class PtzDialog(QDialog):
    _capabilities_ready = Signal(object, str)
    _command_ready = Signal(bool, str)
    log_emitted = Signal(str, str)

    def __init__(self, sdk: HikSDK, user_id: int, channel_no: int, name: str, parent=None):
        super().__init__(parent)
        self.sdk = sdk
        self.user_id = user_id
        self.channel_no = channel_no
        self._motion: tuple[str, int] | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ptz")
        self._stopping = False
        self._stop_retried = False
        self._closing_result = None
        self._command_ready.connect(self._command_finished)
        self._capabilities_ready.connect(self._apply_capabilities)
        self._watchdog = QTimer(self)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self._stop)
        self.setWindowTitle("云台控制")
        self.setMinimumWidth(320)

        root = QVBoxLayout(self)
        root.addWidget(QLabel(name))
        panel = QGridLayout()
        self.buttons = {}
        for command, title, row, col in (
            ("tiltUp", "↑ 上", 0, 1), ("panLeft", "← 左", 1, 0),
            ("panRight", "右 →", 1, 2), ("tiltDown", "↓ 下", 2, 1),
            ("zoomIn", "拉近 +", 3, 0), ("zoomOut", "拉远 −", 3, 2),
        ):
            button = QPushButton(title)
            button.setAutoDefault(False)
            button.setEnabled(False)
            button.pressed.connect(lambda cmd=command: self._start(cmd))
            button.released.connect(self._stop)
            panel.addWidget(button, row, col)
            self.buttons[command] = button
        root.addLayout(panel)

        footer = QHBoxLayout()
        footer.addWidget(QLabel("速度"))
        self.speed = QSpinBox()
        self.speed.setRange(1, 7)
        self.speed.setValue(3)
        footer.addWidget(self.speed)
        footer.addStretch()
        close = QPushButton(icon("close"), "关闭")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        root.addLayout(footer)
        self.status = QLabel("正在读取通道云台能力…")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self._executor.submit(self._read_capabilities)

    def _read_capabilities(self) -> None:
        try:
            commands = self.sdk.ptz_capabilities(self.user_id, self.channel_no)
            message = ""
        except Exception as exc:
            commands = frozenset()
            message = str(exc)
        try:
            self._capabilities_ready.emit(commands, message)
        except RuntimeError:
            pass  # Dialog closed before the device replied.

    def _apply_capabilities(self, commands: frozenset[str], message: str) -> None:
        for command, button in self.buttons.items():
            button.setEnabled(command in commands)
        self.status.setText(message or ("按住操作，松开停止" if commands.intersection(self.buttons) else "该通道未报告可用的云台能力。"))

    def _send(self, command: str, speed: int, stop: bool) -> None:
        try:
            self.sdk.ptz_control(self.user_id, self.channel_no, command, stop=stop, speed=speed)
        except Exception as exc:
            self._command_ready.emit(stop, str(exc))
        else:
            self._command_ready.emit(stop, "")

    def _start(self, command: str) -> None:
        if self._motion is not None or self._closing_result is not None:
            return
        self._stop_retried = False
        self._motion = (command, self.speed.value())
        self._watchdog.start(3000)
        self.status.setText("正在启动云台…")
        self._executor.submit(self._send, *self._motion, False)

    def _stop(self) -> None:
        if self._motion is None or self._stopping:
            return
        self._watchdog.stop()
        self._stopping = True
        self.status.setText("正在停止云台…")
        self._executor.submit(self._send, *self._motion, True)

    def _command_finished(self, stop: bool, error: str) -> None:
        if error:
            self._report_error(error)
        if not stop:
            if not self._stopping:
                if error:
                    self._stop()
                else:
                    self.status.setText("云台运行中，松开停止")
            return
        self._stopping = False
        if error and not self._stop_retried:
            self._stop_retried = True
            self._stop()
            return
        self._motion = None
        if error:
            self._report_error(f"未确认云台停止，请检查设备：{error}")
        else:
            self.status.setText("按住操作，松开停止")
        if self._closing_result is not None:
            self.done(self._closing_result)

    def _report_error(self, message: str) -> None:
        self.status.setText(message)
        self.log_emitted.emit("WARN", message)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self._stop()
        super().changeEvent(event)

    def done(self, result: int) -> None:
        self._closing_result = result
        if self._motion is not None:
            self._stop()
            return
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().done(result)
