from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QVBoxLayout,
)

from app.device_sdk import DeviceSDK
from app.hcnetsdk import ChannelMotionState, HikSDK


def motion_error_text(exc: Exception) -> str:
    """Map Hikvision config errors to actionable operator messages."""
    code = getattr(exc, "error_code", -1)
    if code in (23, 91, 230):
        return "当前录像机或通道不支持修改移动侦测配置。"
    if code in (2, 13):
        return "当前设备账号没有修改配置的权限，请使用有权限的账号。"
    if code in (14, 24):
        return "设备忙或响应超时，请稍后重试。"
    if code == 17:
        return "设备拒绝了配置参数，请确认该通道是否支持移动侦测。"
    return str(exc) or "移动侦测配置读写失败。"


class _MotionWorker(QObject):
    finished = Signal(str, object, str)  # action, state, error


class MotionDetectDialog(QDialog):
    """Read and write Hikvision per-channel motion enable flags."""

    def __init__(
        self,
        sdk: HikSDK | DeviceSDK,
        user_id: int,
        channel_no: int,
        device_name: str,
        channel_name: str,
        parent=None,
    ):
        super().__init__(parent)
        self.sdk = sdk
        self.user_id = user_id
        self.channel_no = channel_no
        self._closing = False
        self._started = False
        self._worker = _MotionWorker()
        self._worker.finished.connect(self._on_worker_finished)
        self.setWindowTitle(f"移动侦测设置 · {channel_name}")
        self.setModal(True)
        self.setMinimumWidth(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        intro = QLabel(
            f"{device_name} · {channel_name}\n"
            "配置会直接写入录像机通道，保存后回读确认。"
        )
        intro.setWordWrap(True)
        intro.setProperty("muted", True)
        root.addWidget(intro)

        self.motion_check = QCheckBox("启用移动侦测")
        self.display_check = QCheckBox("启用动态分析（设备端移动侦测方格）")
        self.display_check.setToolTip(
            "此项修改设备配置。仅需隐藏本机绿色方格时，请使用配置管理中的“启动与预览 → 预览叠加”。"
        )
        root.addWidget(self.motion_check)
        root.addWidget(self.display_check)

        self.sensitivity_label = QLabel()
        self.sensitivity_label.setWordWrap(True)
        self.sensitivity_label.setProperty("muted", True)
        root.addWidget(self.sensitivity_label)

        self.status = QLabel("正在读取设备配置…")
        self.status.setWordWrap(True)
        self.status.setProperty("muted", True)
        root.addWidget(self.status)

        buttons = QDialogButtonBox()
        self.save_btn = buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        self.save_btn.setProperty("accent", True)
        self.cancel_btn = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._set_editable(False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._started:
            self._started = True
            self._start("load")

    def _set_editable(self, editable: bool) -> None:
        self.motion_check.setEnabled(editable)
        self.display_check.setEnabled(editable)
        self.save_btn.setEnabled(editable)

    def _start(
        self,
        action: str,
        *,
        enable_motion: bool = False,
        enable_display: bool = False,
    ) -> None:
        self._set_editable(False)
        self.status.setText("正在读取设备配置…" if action == "load" else "正在保存配置…")

        def run() -> None:
            try:
                if action == "load":
                    state = self.sdk.get_channel_motion(self.user_id, self.channel_no)
                else:
                    state = self.sdk.set_channel_motion(
                        self.user_id,
                        self.channel_no,
                        enable_motion=enable_motion,
                        enable_display=enable_display,
                    )
            except Exception as exc:
                if not self._closing:
                    self._worker.finished.emit(action, None, motion_error_text(exc))
                return
            if not self._closing:
                self._worker.finished.emit(action, state, "")

        threading.Thread(target=run, daemon=True, name="motion-config").start()

    def _on_worker_finished(self, action: str, state: object, error: str) -> None:
        if self._closing:
            return
        if error:
            QMessageBox.warning(self, "移动侦测", error)
            if action == "load":
                self.reject()
            else:
                self._set_editable(True)
                self.status.setText("保存失败，可修改后重试。")
            return
        if not isinstance(state, ChannelMotionState):
            QMessageBox.warning(self, "移动侦测", "设备返回了无效的移动侦测配置。")
            self._set_editable(True)
            self.status.setText("读取失败，请重试。")
            return
        self._apply_state(state)
        if action == "load":
            self._set_editable(True)
            self.status.setText("")
        else:
            self.accept()

    def _apply_state(self, state: ChannelMotionState) -> None:
        self.motion_check.setChecked(state.enabled)
        self.display_check.setChecked(state.display)
        if state.sensitivity == 0xFF:
            text = "当前灵敏度为关闭（0xFF），移动侦测和动态分析不会触发。"
        elif state.sensitivity == 0:
            text = "当前灵敏度为 0，移动侦测和动态分析不会触发，请在设备 Web 中调整灵敏度。"
        else:
            text = f"当前灵敏度：{state.sensitivity}（0–5）。"
        self.sensitivity_label.setText(text)

    def _on_save(self) -> None:
        self._start(
            "save",
            enable_motion=self.motion_check.isChecked(),
            enable_display=self.display_check.isChecked(),
        )

    def done(self, result: int) -> None:
        self._closing = True
        super().done(result)
