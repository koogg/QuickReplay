from __future__ import annotations

import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDateTime, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDateTimeEdit, QDialog, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from app.ffmpeg_helper import find_ffmpeg_executable, remux_to_mp4
from app.hcnetsdk import HikSDK
from app.ui.icons import icon


class ExportDialog(QDialog):
    log_emitted = Signal(str, str)
    _progress = Signal(int, int, str)
    _finished = Signal(object)

    def __init__(
        self, sdk: HikSDK, user_id: int, channel_no: int, camera_label: str,
        start: datetime, end: datetime, directory: Path, parent=None,
        *, additional_channels: tuple[tuple[int, str], ...] = (),
    ):
        super().__init__(parent)
        self.sdk = sdk
        self.user_id = user_id
        self.directory = directory
        self.channels = {channel_no: camera_label}
        self.channels.update(additional_channels)
        self.batch = len(self.channels) > 1
        self.channel_checks: dict[int, QCheckBox] = {}
        self.channel_status: dict[int, QLabel] = {}
        self._percent: dict[int, int] = {}
        self.output_count = 0
        self._cancel = threading.Event()
        self._running = False
        self._custom_path = False
        self.output_path: Path | None = None

        self.setObjectName("RecordingExport")
        self.setWindowTitle("导出回放")
        self.resize(760, min(440, 205 + len(self.channels) * 26) if self.batch else 205)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        if self.batch:
            scroll = QScrollArea()
            scroll.setObjectName("ExportChannels")
            scroll.setWidgetResizable(True)
            scroll.setMinimumHeight(min(240, len(self.channels) * 28))
            channel_list = QWidget()
            channel_list.setObjectName("ExportChannelList")
            channel_layout = QVBoxLayout(channel_list)
            channel_layout.setContentsMargins(8, 8, 8, 8)
            channel_layout.setSpacing(4)
            for channel, name in self.channels.items():
                row = QHBoxLayout()
                check = QCheckBox(name)
                check.setChecked(True)
                check.toggled.connect(self._update_export_button)
                self.channel_checks[channel] = check
                row.addWidget(check)
                status = QLabel()
                status.setWordWrap(True)
                self.channel_status[channel] = status
                row.addWidget(status, 1)
                channel_layout.addLayout(row)
            channel_layout.addStretch()
            scroll.setWidget(channel_list)
            root.addWidget(scroll, 1)
        else:
            title = QLabel(camera_label)
            title.setWordWrap(True)
            title.setStyleSheet("font-weight: 600;")
            root.addWidget(title)

        self.start_edit = self._date_time_edit(start)
        self.end_edit = self._date_time_edit(end)
        time_row = QHBoxLayout()
        time_row.setSpacing(14)
        for label, editor in (("开始时间", self.start_edit), ("截止时间", self.end_edit)):
            caption = QLabel(label)
            caption.setBuddy(editor)
            editor.setAccessibleName(label)
            editor.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            editor.setMinimumWidth(editor.sizeHint().width() + 12)
            time_row.addWidget(caption)
            time_row.addWidget(editor)
        time_row.addStretch()
        root.addLayout(time_row)

        path_label = QLabel("保存目录" if self.batch else "保存位置")
        self.path_edit = QLineEdit()
        path_label.setBuddy(self.path_edit)
        self.path_edit.setAccessibleName(path_label.text())
        self.path_edit.textEdited.connect(self._mark_custom_path)
        self.path_edit.textChanged.connect(self.path_edit.setToolTip)
        root.addWidget(path_label)
        path_row = QHBoxLayout()
        path_row.addWidget(self.path_edit, 1)
        self.browse_button = QPushButton(icon("folder-open"), "浏览…")
        self.browse_button.clicked.connect(self._browse)
        path_row.addWidget(self.browse_button)
        root.addLayout(path_row)
        self._update_path()
        self.start_edit.dateTimeChanged.connect(self._update_path)
        self.end_edit.dateTimeChanged.connect(self._update_path)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.hide()
        root.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.hide()
        root.addWidget(self.progress)

        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel_button = QPushButton(icon("close"), "取消")
        self.cancel_button.clicked.connect(self.reject)
        self.export_button = QPushButton(icon("download"), "导出")
        self.export_button.setDefault(True)
        self.export_button.setProperty("accent", True)
        self.export_button.clicked.connect(self._start_export)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.export_button)
        root.addLayout(actions)
        self._progress.connect(self._show_progress)
        self._finished.connect(self._on_finished)

    @staticmethod
    def _date_time_edit(value: datetime) -> QDateTimeEdit:
        editor = QDateTimeEdit(QDateTime(value))
        editor.setCalendarPopup(True)
        editor.setDisplayFormat("yyyy-MM-dd  HH:mm:ss")
        editor.setKeyboardTracking(False)
        return editor

    def _mark_custom_path(self, *_args) -> None:
        self._custom_path = True

    def _update_path(self) -> None:
        if self._custom_path:
            return
        path = self.directory
        if not self.batch:
            channel = next(iter(self.channels))
            path /= self._filename(channel, self.start_edit.dateTime().toPython(), self.end_edit.dateTime().toPython())
        self.path_edit.setText(str(path))
        self.path_edit.setCursorPosition(0)

    def _filename(self, channel: int, start: datetime, end: datetime) -> str:
        label = self.channels[channel][:80]
        safe_name = "".join(char if char.isalnum() else "_" for char in label)
        if self.batch:
            safe_name += f"_CH{channel}"
        return f"{safe_name}_{start:%Y%m%d_%H%M%S}-{end:%Y%m%d_%H%M%S}.mp4"

    def _browse(self) -> None:
        if self.batch:
            chosen = QFileDialog.getExistingDirectory(self, "选择保存目录", self.path_edit.text())
        else:
            chosen, _ = QFileDialog.getSaveFileName(
                self, "选择保存位置", self.path_edit.text(), "视频文件 (*.mp4)",
                options=QFileDialog.Option.DontConfirmOverwrite,
            )
        if chosen:
            self._mark_custom_path()
            self.path_edit.setText(chosen)
            self.path_edit.setCursorPosition(0)

    def _start_export(self) -> None:
        channels = [channel for channel in self.channels if not self.batch or self.channel_checks[channel].isChecked()]
        if self._running or not channels:
            return
        start = self.start_edit.dateTime().toPython()
        end = self.end_edit.dateTime().toPython()
        if end <= start:
            self._show_status("结束时间须晚于开始时间。")
            return
        entered = self.path_edit.text().strip()
        if not entered or not Path(entered).is_absolute():
            self._show_status("请选择绝对保存位置。")
            return
        path = Path(entered)
        overwrite = False
        if self.batch:
            if path.exists() and not path.is_dir():
                self._show_status("请选择文件夹作为保存目录。")
                return
            jobs = {channel: path / self._filename(channel, start, end) for channel in channels}
        else:
            if path.is_dir():
                self._show_status("请选择文件作为保存位置。")
                return
            if path.suffix.lower() != ".mp4":
                path = path.with_name(path.name + ".mp4")
            overwrite = path.is_file()
            if overwrite:
                answer = QMessageBox.question(self, "覆盖文件", f"确认覆盖 {path.name}？")
                if answer != QMessageBox.StandardButton.Yes:
                    return
            jobs = {channels[0]: path}

        self._cancel.clear()
        self._percent = dict.fromkeys(channels, 0)
        self._set_running(True)
        self.cancel_button.setText("取消")
        self.progress.show()
        self.progress.setValue(0)
        self._show_status("正在准备导出…")
        if self.batch:
            for channel in channels:
                self.channel_status[channel].setText("等待导出")
        threading.Thread(
            target=self._run, args=(start, end, jobs, overwrite), daemon=True, name="recording-export",
        ).start()

    def _update_export_button(self) -> None:
        self.export_button.setEnabled(not self._running and (not self.batch or any(
            check.isChecked() for check in self.channel_checks.values()
        )))

    def _set_running(self, running: bool) -> None:
        self._running = running
        for widget in (self.start_edit, self.end_edit, self.path_edit, self.browse_button, *self.channel_checks.values()):
            widget.setEnabled(not running)
        self._update_export_button()
        self.cancel_button.setEnabled(True)

    def _show_status(self, message: str) -> None:
        self.status.setText(message)
        self.status.show()

    def _show_progress(self, channel: int, percent: int, message: str) -> None:
        if not self._running or channel not in self._percent:
            return
        self._percent[channel] = percent
        self.progress.setValue(sum(self._percent.values()) // len(self._percent))
        if self.batch:
            self.channel_status[channel].setText(message)
            self.channel_status[channel].setToolTip(message)
        elif not self._cancel.is_set():
            self._show_status(message)

    def _on_finished(self, results: list[tuple[int, Path | None, str]]) -> None:
        succeeded = 0
        for channel, path, message in results:
            if path is not None:
                self.output_path = path
                self.output_count += 1
                succeeded += 1
                self.log_emitted.emit("INFO", f"{message}：{path}")
                if self.batch:
                    self.channel_checks[channel].setChecked(False)
            else:
                level = "INFO" if message == "已取消导出" else "ERROR"
                self.log_emitted.emit(level, f"{self.channels[channel]} · {message}")
        self._set_running(False)

        if self.batch:
            summary = f"本次已保存 {succeeded}/{len(results)} 路"
            if self._cancel.is_set():
                summary = f"导出已取消，{summary}"
            self._show_status(summary)
        else:
            self._show_status(results[0][2])

        if succeeded == len(results):
            self.progress.setValue(100)
            if not self.batch:
                self.path_edit.setText(str(self.output_path))
            for widget in (self.start_edit, self.end_edit, self.path_edit, self.browse_button, *self.channel_checks.values()):
                widget.setEnabled(False)
            self.export_button.hide()
            self.cancel_button.setText("完成")
            self.cancel_button.setIcon(icon("check"))
        elif self._cancel.is_set() and not self.batch:
            super().reject()
        elif self.batch:
            self.cancel_button.setText("关闭")

    def reject(self) -> None:
        if self._running:
            self._cancel.set()
            self.cancel_button.setEnabled(False)
            self._show_status("正在取消导出…")
        elif self.output_path is not None:
            self.accept()
        else:
            super().reject()

    def _run(self, start: datetime, end: datetime, jobs: dict[int, Path], overwrite: bool) -> None:
        results = []
        with ThreadPoolExecutor(max_workers=min(2, len(jobs)), thread_name_prefix="recording-download") as pool:
            pending = {
                pool.submit(self._export_one, channel, start, end, path, overwrite): channel
                for channel, path in jobs.items()
            }
            for future in as_completed(pending):
                channel = pending[future]
                try:
                    path, message = future.result()
                except Exception as exc:
                    path, message = None, f"导出失败：{exc}"
                results.append((channel, path, message))
                if self.batch:
                    self._progress.emit(channel, 100, f"{message} · {path.name}" if path else message)
        self._finished.emit(results)

    def _export_one(
        self, channel: int, start: datetime, end: datetime, path: Path, overwrite: bool,
    ) -> tuple[Path | None, str]:
        if self._cancel.is_set():
            return None, "已取消导出"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the download and the remuxed file on the destination volume.
        # Publishing is then a rename instead of copying every exported file twice.
        staging = path.parent / f".qr-{uuid.uuid4().hex[:8]}.tmp"
        try:
            staging.mkdir()
            raw = staging / "recording.mp4"
            self._download(channel, start, end, raw)
            if self._cancel.is_set():
                return None, "已取消导出"
            if not raw.is_file() or raw.stat().st_size == 0:
                raise RuntimeError("所选时间没有可导出的录像数据")
            if any(staging.glob("recording_*.mp4")):
                raise RuntimeError("录像下载生成了多段，请缩短时间范围后重试")
            result = raw
            message = ""
            ffmpeg = find_ffmpeg_executable()
            if ffmpeg:
                self._progress.emit(channel, 92, "正在封装 MP4…")
                mp4 = staging / "converted.mp4"
                ok, detail = remux_to_mp4(raw, mp4, ffmpeg_exe=ffmpeg, cancelled=self._cancel.is_set)
                if self._cancel.is_set():
                    return None, "已取消导出"
                if ok:
                    result = mp4
                    message = detail
                else:
                    self.log_emitted.emit("WARN", detail)
            if self._cancel.is_set():
                return None, "已取消导出"
            if result == raw:
                # Never publish an unverified download over an existing MP4.
                original = path.with_suffix(f".{uuid.uuid4().hex[:8]}.raw")
                raw.rename(original)
                return None, f"MP4 未生成，原始录像另存为 {original}"
            if overwrite:
                result.replace(path)
            elif self.batch:
                base = path
                index = 1
                while not self._cancel.is_set():
                    try:
                        result.rename(path)
                        break
                    except FileExistsError:
                        index += 1
                        path = base.with_name(f"{base.stem}_{index}{base.suffix}")
                else:
                    return None, "已取消导出"
            else:
                result.rename(path)
            return path, message
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _download(self, channel: int, start: datetime, end: datetime, raw: Path) -> None:
        handle = self.sdk.start_download_by_time(self.user_id, channel, start, end, raw)
        try:
            last_position = -1
            last_progress = time.monotonic()
            while not self._cancel.is_set():
                percent = self.sdk.get_download_pos(handle)
                if not 0 <= percent <= 100:
                    raise RuntimeError("录像机返回下载错误或所选时段没有录像")
                if percent == 100:
                    return
                if percent != last_position:
                    last_position = percent
                    last_progress = time.monotonic()
                    self._progress.emit(channel, int(percent * 0.88), f"正在导出录像（{percent}%）…")
                elif time.monotonic() - last_progress > 90:
                    raise TimeoutError("录像下载超时")
                self._cancel.wait(0.35)
        finally:
            self.sdk.stop_download(handle)
