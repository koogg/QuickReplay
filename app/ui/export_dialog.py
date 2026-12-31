from __future__ import annotations

import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QDateTime, QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from app.diagnostics import trace
from app.ffmpeg_helper import find_ffmpeg_executable, remux_to_mp4, probe_segment
from app.export_checkpoint import ExportCheckpoint
from app.media_timing import RecordingPlan
from app.export_queue import DownloadProgress, DownloadTimeout, ExportQueue, ExportSpace
from app.sdk_errors import DownloadError, DownloadStopError, SDKError
from app.ui.icons import icon


@dataclass(eq=False)
class PlaybackRelease:
    camera: tuple[str, int, int]
    ready: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)


def _volume_bytes(raw):
    # Windows directory entries already contain sizes, including closed volumes.
    with os.scandir(raw.parent) as entries:
        return sum(entry.stat().st_size for entry in entries
                   if entry.name == raw.name or re.fullmatch(r"recording_\d+\.mp4", entry.name, re.I))


class ExportDialog(QDialog):
    RETRY_DELAYS = (1, 3, 6)
    release_requested = Signal(object)
    release_finished = Signal(object)
    check_connection = Signal(str, int)
    log_emitted = Signal(str, str)
    _progress = Signal(int, int, str)
    _finished = Signal(object)
    changed = Signal(object)
    completed = Signal(object)

    def __init__(
        self, sdk, user_id: int, channel_no: int, camera_label: str,
        start: datetime, end: datetime, directory: Path, parent=None,
        *, additional_channels: tuple[tuple[int, str], ...] = (), download_workers: int = 2, sources=None,
    ):
        super().__init__(parent)
        self.sdk = sdk
        self.user_id = user_id
        self.download_workers = download_workers
        self.download_events = None
        self.directory = directory
        self.destination = directory
        self.center = None
        self.device_id = ""
        self.future = None
        # Mixed batches use local row IDs; the SDK only receives the native channel.
        self.sources = dict(sources or {})
        self._verify_channels = set()
        self._lost = {}
        self._releases = {}
        self._folders = {}
        for device, _, _, name in self.sources.values():
            if device in self._folders:
                continue
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name[:60]) or "录像机"
            if os.path.isreserved(safe):
                safe = "_" + safe
            folder = safe
            suffix = 2
            while folder.casefold() in {s.casefold() for s in self._folders.values()}:
                folder = f"{safe}_{suffix}"
                suffix += 1
            self._folders[device] = folder
        self.channels = {channel_no: camera_label}
        self.channels.update(additional_channels)
        self.batch = len(self.channels) > 1
        self.channel_checks: dict[int, QCheckBox] = {}
        self.channel_bars: dict[int, QProgressBar] = {}
        self.channel_status: dict[int, QLabel] = {}
        self._percent: dict[int, int] = {}
        self.output_count = 0
        self._overwrite_stat = None
        self._cancel = threading.Event()
        self._running = False
        self._split_minutes = 0
        self._part_progress = {}
        self._tasks = {}
        self.space = ExportSpace()
        self._sizes = {}
        self._probes = {}
        self._checkpoints = {}
        self._custom_path = False
        self.output_path: Path | None = None

        self.setObjectName("RecordingExport")
        self.setWindowTitle("导出回放")
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.resize(860 if self.batch else 760, 205)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        if self.batch:
            scroll = QScrollArea()
            scroll.setObjectName("ExportChannels")
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            channel_list = QWidget()
            channel_list.setObjectName("ExportChannelList")
            channel_layout = QGridLayout(channel_list)
            channel_layout.setContentsMargins(8, 8, 8, 8)
            channel_layout.setHorizontalSpacing(16)
            channel_layout.setVerticalSpacing(6)
            channel_layout.setColumnStretch(1, 1)
            for col, title in enumerate(("录像机 / 通道", "导出状态")):
                heading = QLabel(title)
                heading.setProperty("muted", True)
                channel_layout.addWidget(heading, 0, col)
            for row, (channel, name) in enumerate(self.channels.items(), 1):
                check = QCheckBox()
                label = check.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 228)
                check.setText(label.replace("&", "&&"))
                check.setToolTip(name)
                check.setAccessibleName(name)
                check.setChecked(not self.sources or self.sources[channel][1] >= 0)
                check.toggled.connect(self._update_export_button)
                self.channel_checks[channel] = check
                channel_layout.addWidget(check, row, 0)
                status = QLabel("待导出" if check.isChecked() else "未选择")
                status.setTextFormat(Qt.TextFormat.PlainText)
                status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                check.toggled.connect(lambda selected, c=channel: self._selection_changed(c, selected))
                if self.sources and self.sources[channel][1] < 0:
                    status.setText("录像机未连接")
                status.setWordWrap(True)
                self.channel_status[channel] = status
                bar = QProgressBar()
                bar.setTextVisible(False)
                bar.setFixedHeight(5)
                bar.setValue(0)
                bar.hide()
                self.channel_bars[channel] = bar
                detail = QVBoxLayout()
                detail.setSpacing(3)
                detail.addWidget(status)
                detail.addWidget(bar)
                channel_layout.addLayout(detail, row, 1)
            channel_layout.setRowStretch(len(self.channels) + 1, 1)
            scroll.setWidget(channel_list)
            # Reserve two lines per task, including the progress strip and grid spacing.
            line = status.fontMetrics().lineSpacing()
            row_height = max(check.sizeHint().height(), 2 * line + 8) + channel_layout.verticalSpacing()
            base = 16 + 2 * scroll.frameWidth() + heading.sizeHint().height()
            scroll.setMinimumHeight(base + min(3, len(self.channels)) * row_height)
            self.resize(self.width(), 275 + base + min(6, len(self.channels)) * row_height)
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
        self.split = QComboBox()
        self.split.addItem("按原时段下载", 0)
        self.split.addItem("每 30 分钟分段", 30)
        self.split.addItem("每 1 小时分段", 60)
        self.split.setToolTip("分段下载后合并为 MP4。失败或取消时保留已完成分段，再次导出到相同位置时校验并复用。")
        time_row.addWidget(self.split)
        self.deep_check = QCheckBox("全量解码校验")
        self.deep_check.setToolTip("保存前完整解码输出视频及音频，耗时较长，可随时取消。")
        self._deep_check = False
        time_row.addWidget(self.deep_check)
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
        self.background = QPushButton("最小化到下载任务")
        self.background.setToolTip("收起窗口，已开始的下载继续运行。点击主窗口右下角「下载任务」恢复。")
        self.background.clicked.connect(self._minimize_to_tasks)
        self.background.hide()
        actions.addWidget(self.background)
        actions.addStretch()
        self.cancel_button = QPushButton(icon("close"), "取消")
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.clicked.connect(self._cancel_or_close)
        self.export_button = QPushButton(icon("download"), "导出")
        self.export_button.setDefault(True)
        self.export_button.setProperty("accent", True)
        self.export_button.clicked.connect(self._start_export)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.export_button)
        root.addLayout(actions)
        self._progress.connect(self._show_progress)
        self._finished.connect(self._on_finished)
        summary = QHBoxLayout()
        self.selection_info = QLabel()
        summary.addWidget(self.selection_info)
        summary.addStretch()
        self.selection_buttons = []
        if self.batch:
            for title, selected in (("全选", True), ("取消全选", False)):
                button = QPushButton(title)
                button.clicked.connect(lambda checked=False, value=selected: self._select_all(value))
                self.selection_buttons.append(button)
                summary.addWidget(button)
        root.insertLayout(1, summary)
        self.start_edit.dateTimeChanged.connect(self._update_export_button)
        self.end_edit.dateTimeChanged.connect(self._update_export_button)
        self._update_export_button()

    def showEvent(self, event):
        self.background.setVisible(self.center is not None)
        super().showEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized() and self.center is not None:
            QTimer.singleShot(0, self, self._minimize_to_tasks)

    def _minimize_to_tasks(self):
        if self.center is not None and not self.isHidden():
            self.center.minimize_job(self)

    def _selection_changed(self, channel, selected):
        if self._running:
            return
        status = self.channel_status[channel]
        if self.sources and self.sources[channel][1] < 0:
            return
        status.setText("待导出" if selected else "未选择")
        status.setToolTip("")
        self.channel_bars[channel].hide()

    def _select_all(self, selected):
        for check in self.channel_checks.values():
            if check.isEnabled():
                check.setChecked(selected)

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
            number = self.sources[channel][2] if self.sources else channel
            safe_name += f"_CH{number}"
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
        if self.center is not None and not self.center.allowed:
            return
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
            jobs = {}
            for channel in channels:
                directory = path / self._folders[self.sources[channel][0]] if self.sources else path
                jobs[channel] = directory / self._filename(channel, start, end)
        else:
            if path.is_dir():
                self._show_status("请选择文件作为保存位置。")
                return
            if path.suffix.lower() != ".mp4":
                path = path.with_name(path.name + ".mp4")
            overwrite = path.is_file()
            if overwrite:
                try:
                    self._overwrite_stat = path.stat()
                except OSError as exc:
                    self._show_status(f"无法检查原文件：{exc}")
                    return
                answer = QMessageBox.question(self, "覆盖文件", f"确认覆盖 {path.name}？")
                if answer != QMessageBox.StandardButton.Yes:
                    return
            jobs = {channels[0]: path}

        if self.center is not None and self.sources:
            for key in channels:
                device, _, number, name = self.sources[key]
                session = self.center.manager.get_session(device)
                if session.status != "online" or session.user_id < 0:
                    self._show_status(f"请先连接 {name} 或取消勾选该录像机。")
                    return
                self.sources[key] = (device, session.user_id, number, name)
            self._lost = {key: threading.Event() for key in channels}
        elif self.center is not None:
            session = self.center.manager.get_session(self.device_id)
            if session.status != "online" or session.user_id != self.user_id:
                self._show_status("设备会话已变更，请从当前回放重新导出。")
                return
        self.output_path = None
        self.destination = path if self.batch else path.parent
        self._split_minutes = self.split.currentData()
        self._deep_check = self.deep_check.isChecked()
        self._cancel.clear()
        # Keep only the verification flag. A session may close before remux starts.
        keyed = getattr(self.sdk, "uses_stream_key", None)
        self._verify_channels = {
            ch for ch in channels if callable(keyed)
            and keyed(self.sources[ch][1] if self.sources else self.user_id) is True
        }
        self._percent = dict.fromkeys(channels, 0)
        self._set_running(True)
        self.progress.show()
        self.progress.setValue(0)
        self._show_status("正在准备导出…")
        if self.batch:
            for channel in channels:
                self.channel_status[channel].setText("等待导出")
                self.channel_status[channel].setToolTip("")
                self.channel_bars[channel].setValue(0)
                self.channel_bars[channel].show()
        if self.center is not None:
            self.center.submit(self, start, end, jobs, overwrite)
        else:
            threading.Thread(
                target=self._run, args=(start, end, jobs, overwrite), daemon=True, name="recording-export",
            ).start()

    def _update_export_button(self) -> None:
        count = sum(c.isChecked() for c in self.channel_checks.values()) if self.batch else 1
        seconds = self.start_edit.dateTime().secsTo(self.end_edit.dateTime())
        duration = str(timedelta(seconds=seconds)) if seconds > 0 else "结束时间须晚于开始时间"
        self.selection_info.setText(f"已选择 {count} 路 · {duration}")
        self.export_button.setEnabled(not self._running and count > 0 and seconds > 0)
        for button in self.selection_buttons:
            button.setEnabled(not self._running and not self.export_button.isHidden())

    def _set_running(self, running: bool) -> None:
        self._running = running
        self.cancel_button.setText("取消导出" if running else "关闭")
        self.background.setVisible(self.center is not None)
        for widget in (self.start_edit, self.end_edit, self.path_edit, self.browse_button, self.split, self.deep_check, *self.channel_checks.values()):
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
            self.channel_bars[channel].setValue(percent)
            self.channel_status[channel].setText(message)
            self.channel_status[channel].setToolTip(message)
        if not self._cancel.is_set():
            self._show_status(f"{self.channels[channel]} · {message}" if self.batch else message)
        self.changed.emit(self)

    def _on_finished(self, results: list[tuple[int, Path | None, str]]) -> None:
        succeeded = 0
        for channel, path, message in results:
            trace("导出结束", task=self._tasks.get(channel), saved=path is not None, cancelled=self._cancel.is_set())
            if path is not None:
                self.output_path = path
                self.output_count += 1
                succeeded += 1
                self.log_emitted.emit("INFO", f"{message}：{path}")
                if self.batch:
                    self.channel_checks[channel].setChecked(False)
                    self.channel_status[channel].setText("已保存 · 存在录像空档" if "录像空档" in message else "已保存")
                    self.channel_status[channel].setToolTip(f"{message}\n{path}")
            else:
                if self.batch:
                    self.channel_bars[channel].hide()
                level = "INFO" if message == "已取消导出" else "ERROR"
                self.log_emitted.emit(level, f"{self.channels[channel]} · {message}")
        self.completed_ok = bool(results) and succeeded == len(results) and not self._cancel.is_set()
        self._set_running(False)

        if self.batch:
            summary = f"本次已保存 {succeeded}/{len(results)} 路"
            gaps = sum(bool(path and "录像空档" in message) for _, path, message in results)
            if gaps:
                summary += f" · {gaps} 路存在录像空档"
            if self._cancel.is_set():
                summary = f"导出已取消，{summary}"
            self._show_status(summary)
        else:
            self._show_status(results[0][2])

        if succeeded == len(results):
            self.progress.setValue(100)
            if not self.batch:
                self.path_edit.setText(str(self.output_path))
            for widget in (self.start_edit, self.end_edit, self.path_edit, self.browse_button, self.split, self.deep_check, *self.channel_checks.values()):
                widget.setEnabled(False)
            self.export_button.hide()
            for button in self.selection_buttons:
                button.hide()
            self.cancel_button.setText("完成")
            self.cancel_button.setIcon(icon("check"))
        elif self._cancel.is_set() and not self.batch:
            super().reject()
        elif self.batch:
            self.cancel_button.setText("关闭")
        self.completed.emit(self)

    def cancel_task(self) -> None:
        if not self._running or self._cancel.is_set():
            return
        self._cancel.set()
        self.cancel_button.setEnabled(False)
        self._show_status("正在取消导出…")
        self.changed.emit(self)
        if self.future is not None and self.future.cancel():
            self._on_finished([(ch, None, "已取消导出") for ch in self._percent])

    def _cancel_or_close(self) -> None:
        if self._running:
            self.cancel_task()
        else:
            self.reject()

    def reject(self) -> None:
        # QDialog routes both the title-bar close action and Esc here.
        if self._running:
            prompt = QMessageBox(self)
            prompt.setWindowTitle("导出任务尚未完成")
            prompt.setIcon(QMessageBox.Icon.Question)
            prompt.setText("是否最小化窗口，让导出任务在后台继续？")
            if self.center is not None:
                prompt.setInformativeText("点击主窗口右下角「下载任务」可查看进度或恢复窗口。")
            minimize = prompt.addButton(self.background.text() if self.center is not None else "最小化",
                                        QMessageBox.ButtonRole.AcceptRole)
            stay = prompt.addButton("留在此窗口", QMessageBox.ButtonRole.RejectRole)
            prompt.setDefaultButton(minimize)
            prompt.setEscapeButton(stay)
            prompt.exec()
            if prompt.clickedButton() is minimize:
                if self.center is not None:
                    self._minimize_to_tasks()
                else:
                    self.showMinimized()
            prompt.deleteLater()
        elif self.output_path is not None:
            self.accept()
        else:
            super().reject()

    def _run(self, start: datetime, end: datetime, jobs: dict[int, Path], overwrite: bool) -> None:
        queue = ExportQueue()
        try:
            queue.submit(self, start, end, jobs, overwrite).result()
        finally:
            queue.shutdown()

    def _export_one(
        self, channel: int, start: datetime, end: datetime, path: Path, overwrite: bool,
    ) -> tuple[Path | None, str]:
        raw = self._stage_download(channel, start, end, path)
        return self._publish(channel, raw, path, overwrite) if raw else (None, "已取消导出")

    def _stage_download(self, channel: int, start: datetime, end: datetime, path: Path) -> Path | None:
        if self._cancel.is_set():
            return None
        device, user, number = self.sources[channel][:3] if self.sources else (self.device_id, self.user_id, channel)
        if self.center and self.center.channel_guard and not self.center.channel_guard(device, user, number):
            raise PermissionError("通道未授权，已停止导出")
        path.parent.mkdir(parents=True, exist_ok=True)
        dahua = getattr(self.sdk, "is_dahua", lambda _: False)(user) is True
        vendor = "dahua" if dahua else "hikvision"
        task = self._tasks[channel] = uuid.uuid4().hex[:12]
        free = shutil.disk_usage(path.parent).free
        trace("开始导出", task=task, session=user, vendor="大华" if dahua else "海康",
              channel=self.sources[channel][2] if self.sources else channel,
              start=start, end=end, split=self._split_minutes, free=free)
        if not free:
            raise OSError("导出磁盘没有剩余空间")
        # Keep the download and the remuxed file on the destination volume.
        # Publishing is then a rename instead of copying every exported file twice.
        staging = path.parent / f".qr-{uuid.uuid4().hex[:8]}.tmp"
        staging.mkdir()
        raw = staging / "recording.mp4"
        step = timedelta(minutes=self._split_minutes) if self._split_minutes else end - start
        cursor = start
        completed = 0
        reused = 0
        probes = {}
        inspector = None
        stop_hash = threading.Event()
        checkpoint = None
        began = time.perf_counter()
        def retain():
            return self._keep_parts(staging, path, checkpoint)

        try:
            records = []
            if getattr(self.sdk, "supports_search_cancel", False) is True:
                self._progress.emit(channel, 0, "核对设备录像覆盖时段…")
                try:
                    records = self.sdk.find_recordings(user, number, start, end, cancelled=self._cancel.is_set)
                except Exception as exc:
                    self.log_emitted.emit("WARN", f"无法查询录像索引，按完整请求时长校验：{exc}")
            if self._cancel.is_set():
                shutil.rmtree(staging, ignore_errors=True)
                return None
            invalid = getattr(records, "invalid", 0) + sum(r.stop_time <= r.start_time for r in records)
            trace("录像索引", task=task, count=len(records), invalid=invalid,
                  coverage="index" if records and not invalid else "full")
            if invalid:
                self.log_emitted.emit("WARN", f"录像索引含 {invalid} 条异常记录，按完整请求时长校验")
                records = []
            plan = RecordingPlan.build(start, end, step, records)
            estimate = self.space.estimate(records, plan.expected)
            peak, free = self.space.check(task, path.parent, estimate)
            self._sizes[channel] = (estimate, 0)
            hint = f"预计峰值 {peak/1048576:.1f} MiB" if peak else "索引无大小，按实际写入量检查"
            self.log_emitted.emit("INFO", f"{self.channels[channel]} {hint}，磁盘剩余 {free/1048576:.1f} MiB")
            self._progress.emit(channel, 0, hint)
            # Keep the same recovery context for SDK volumes and timed slices.
            resumable = bool(device and self._split_minutes and start + step < end)
            identity = None
            if resumable:
                identity = getattr(self.sdk, "export_identity", lambda _: None)(user)
                if not isinstance(identity, str) or not identity:
                    identity = None
                    self.log_emitted.emit("WARN", "未确认录像机身份，禁用旧分段自动复用")
            checkpoint = ExportCheckpoint(path, device if resumable else None, number, start, end,
                                          self._split_minutes, identity=identity, plan=plan, vendor=vendor)
            for cursor, until, covered in plan.slices:
                if self._cancel.is_set():
                    break
                target = raw if not completed else staging / f"part-{completed:05}" / raw.name
                target.parent.mkdir(exist_ok=True)
                self._part_progress[channel] = ((cursor - start) / (end - start), (until - cursor) / (end - start))
                trace("准备分段", task=task, index=completed+1, start=cursor, end=until, covered=covered)
                restored = resumable and checkpoint.restore(completed, target, self._cancel.is_set)
                if restored:
                    reused += 1
                    self.log_emitted.emit("INFO", f"{self.channels[channel]} 已校验并复用第 {completed + 1} 段")
                elif not self._cancel.is_set():
                    self._download(channel, cursor, until, target)
                if self._cancel.is_set():
                    break
                if not target.is_file() or not target.stat().st_size:
                    raise RuntimeError(f"{cursor:%m-%d %H:%M} 起没有可导出的录像数据")
                segment_size = _volume_bytes(target)
                written = self._sizes[channel][1] + segment_size
                self._sizes[channel] = estimate, written
                if resumable and not restored:
                    try:
                        checkpoint.remember(completed, target)
                    except OSError as exc:
                        self.log_emitted.emit("WARN", f"无法记录分段：{exc}")
                trace("分段完成", task=task, index=completed+1, bytes=segment_size, reused=bool(restored))
                if completed + 1 < len(plan.slices):
                    if inspector is None:
                        exe = find_ffmpeg_executable()
                        inspector = ThreadPoolExecutor(1, thread_name_prefix="segment-probe")
                    if exe:
                        probes[target] = inspector.submit(probe_segment, target, exe, self._cancel.is_set)
                    # Overlap large slice verification with the next download.
                    # Do not extend publication or shutdown for a pending hash.
                    if (resumable and completed in checkpoint.pending and checkpoint.identity
                            and sum(s.st_size for s in checkpoint.pending[completed].values()) >= 1048576):
                        inspector.submit(checkpoint.verify, completed, target.parent,
                                         lambda: self._cancel.is_set() or stop_hash.is_set())
                completed += 1
                self.space.check(task, staging, estimate, written, complete=completed == len(plan.slices))
            if inspector:
                stop_hash.set()
                self._progress.emit(channel, 85, "等待分片分析完成…")
                trace("等待分片探测", task=task, pending=sum(not f.done() for f in probes.values()))
                inspector.shutdown(wait=True, cancel_futures=self._cancel.is_set())
            if self._cancel.is_set():
                if checkpoint and checkpoint.available:
                    self.log_emitted.emit("INFO", f"已保留可续传分段：{retain()}")
                else:
                    shutil.rmtree(staging, ignore_errors=True)
                return None
            if probes:
                self._probes[channel] = {p: f.result() for p, f in probes.items() if not f.exception()}
            elapsed = time.perf_counter() - began
            files = list(staging.rglob("recording*.mp4"))
            size = sum(p.stat().st_size for p in files)
            speed = f"复用 {reused} 个时段" if reused else f"平均 {size / max(elapsed, .001) / 1048576:.2f} MiB/s"
            self.log_emitted.emit("INFO", f"{self.channels[channel]} 下载完成，耗时 {elapsed:.1f} 秒，"
                                  f"{completed} 个时段，{len(files)} 个文件，{size} 字节，{speed}")
            trace("下载完成", task=task, elapsed=round(elapsed, 2), bytes=size, segments=completed,
                  files=len(files), reused=reused, avg_mib_s=None if reused else round(size/max(elapsed, .001)/1048576, 2))
            self._progress.emit(channel, 85, "等待封装 MP4…")
            self._checkpoints[channel] = checkpoint
            return raw
        except Exception as exc:
            trace("下载失败", task=task, error=type(exc).__name__, completed=completed)
            if inspector:
                stop_hash.set()
                inspector.shutdown(wait=True, cancel_futures=True)
            if isinstance(exc, DownloadStopError):
                raise RuntimeError(f"{exc}，未移动或删除临时录像：{staging}") from exc
            if ((checkpoint and checkpoint.available) or
                    (not self._cancel.is_set() and (completed or any(staging.rglob("recording_*.mp4"))))):
                saved = retain()
                raise RuntimeError(f"{exc}，已完成 {completed} 段，保留数据（末段可能不完整）：{saved}，"
                                   f"可从 {cursor:%Y-%m-%d %H:%M:%S} 重试") from exc
            shutil.rmtree(staging, ignore_errors=True)
            raise
        finally:
            self._sizes.pop(channel, None)
            if channel not in self._checkpoints:
                self.space.release(task)
            self._part_progress.pop(channel, None)
            release = self._releases.pop(channel, None)
            if release is not None:
                release.finished.set()
                self.release_finished.emit(release)

    def _keep_parts(self, staging, path, checkpoint=None):
        saved = path.with_suffix(f".{uuid.uuid4().hex[:8]}.parts")
        try:
            staging.rename(saved)
        except OSError:
            saved = staging
        if checkpoint:
            try:
                checkpoint.save(saved, self._cancel.is_set, lambda msg: self.log_emitted.emit("INFO", msg))
                if any(str(i) not in checkpoint.records for i in checkpoint.pending):
                    self.log_emitted.emit("WARN", "未完成校验的分段已保留，重试时会重新下载这些分段")
                if not checkpoint.identity or not checkpoint.records or saved == staging:
                    self.log_emitted.emit("WARN", f"分片仅供手工恢复：{saved}")
            except OSError as exc:
                self.log_emitted.emit("WARN", f"无法记录续传进度：{exc}")
        return saved

    @staticmethod
    def _extra_parts(staging: Path) -> tuple[Path, ...]:
        result = []
        for index, folder in enumerate((staging, *sorted(staging.glob("part-*")))):
            if index and folder.name != f"part-{index:05}":
                raise ValueError("录像时段编号不连续")
            if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
                raise ValueError("录像分片目录异常")
            if folder != staging:
                result.append(folder / "recording.mp4")
            numbered = {}
            for file in folder.glob("recording_*.mp4"):
                match = re.fullmatch(r"recording_(\d+)\.mp4", file.name, re.I)
                if not match or int(match[1]) in numbered:
                    raise ValueError("无法确定录像分片顺序")
                numbered[int(match[1])] = file
            if numbered:
                first = min(numbered)
                if first not in (0, 1, 2) or max(numbered) - first + 1 != len(numbered):
                    raise ValueError("录像分片编号不连续")
                result.extend(numbered[i] for i in sorted(numbered))
        for file in (staging / "recording.mp4", *result):
            if file.is_symlink() or not file.is_file() or not file.stat().st_size:
                raise ValueError(f"录像分片缺失或无效：{file.name}")
        return tuple(result)

    def _publish(self, channel: int, raw: Path, path: Path, overwrite: bool) -> tuple[Path | None, str]:
        staging = raw.parent
        probes = self._probes.pop(channel, None)
        checkpoint = self._checkpoints.pop(channel, None)
        plan = checkpoint.plan if checkpoint else None
        began = time.perf_counter()
        cleanup = True
        try:
            if self._cancel.is_set():
                return None, "已取消导出"
            result = raw
            message = ""
            parts = self._extra_parts(staging)
            ffmpeg = find_ffmpeg_executable()
            if ffmpeg:
                task = self._tasks.get(channel, "")
                free = shutil.disk_usage(staging).free
                size = sum(p.stat().st_size for p in (raw, *parts))
                trace("准备封装", task=task, free=free, source_bytes=size)
                self.space.check(task, staging, size, size, complete=True)
                self._progress.emit(channel, 86, "正在分析录像…")
                mp4 = staging / "converted.mp4"
                options = {"verify_frame": True} if channel in self._verify_channels else {}
                if self._deep_check:
                    options["deep_check"] = True
                if probes:
                    options["probes"] = probes
                ok, detail = remux_to_mp4(raw, mp4, ffmpeg_exe=ffmpeg, cancelled=self._cancel.is_set,
                                          log_cb=lambda msg: self.log_emitted.emit("INFO", f"{self.channels[channel]} {msg}"),
                                          parts=parts, task=task, vendor=checkpoint.vendor if checkpoint else None,
                                          expected_seconds=plan.expected if plan else None,
                                          requested_seconds=plan.requested if plan else None,
                                          slice_seconds=plan.lengths if plan else (),
                                          invalid_slice=checkpoint.invalidate if checkpoint else None,
                                          progress=lambda pct, msg: self._progress.emit(channel, pct, msg), **options)
                trace("封装结束", task=task, success=ok, cancelled=self._cancel.is_set(),
                      elapsed=round(time.perf_counter()-began, 2))
                if self._cancel.is_set():
                    return None, "已取消导出"
                if ok:
                    result = mp4
                    message = f"已合并 {len(parts)+1} 段，{detail}" if parts else detail
                else:
                    self.log_emitted.emit("WARN", detail)
            if self._cancel.is_set():
                return None, "已取消导出"
            if result == raw:
                hint = "请核对码流密钥、录像加密和编码格式。" if channel in self._verify_channels else ""
                if ffmpeg:
                    hint += detail[:180] + "。"
                if parts:
                    cleanup = False
                    saved = self._keep_parts(staging, path, checkpoint)
                    trace("保留原始录像", task=self._tasks.get(channel), format="parts")
                    return None, f"{hint}未合并，原始录像分片已保留：{saved}"
                # Never publish an unverified download over an existing MP4.
                trace("保留原始录像", task=self._tasks.get(channel), format="raw")
                original = path.with_suffix(f".{uuid.uuid4().hex[:8]}.raw")
                raw.rename(original)
                return None, f"{hint}MP4 未生成，原始录像另存为 {original}"
            if overwrite:
                before = self._overwrite_stat
                now = path.stat()
                if (before is None or not os.path.samestat(before, now)
                        or before.st_mtime_ns != now.st_mtime_ns or before.st_size != now.st_size):
                    raise RuntimeError("确认覆盖后目标文件已变更，未覆盖新文件")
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
            if checkpoint:
                checkpoint.published()
                checkpoint = None
            self.log_emitted.emit("INFO", f"{self.channels[channel]} 封装完成，耗时 {time.perf_counter()-began:.1f} 秒")
            return path, message
        except Exception as exc:
            cleanup = False
            saved = self._keep_parts(staging, path, checkpoint)
            return None, f"导出失败：{exc}，已保留录像：{saved}"
        finally:
            self.space.release(self._tasks.get(channel))
            if cleanup and checkpoint and checkpoint.available and self._cancel.is_set():
                saved = self._keep_parts(staging, path, checkpoint)
                self.log_emitted.emit("INFO", f"已保留可续传分段：{saved}")
            elif cleanup:
                shutil.rmtree(staging, ignore_errors=True)

    def _start_download(self, channel, device, user, number, start, end, raw):
        """Retry only creation failures, never restart an accepted transfer."""
        lost = self._lost.get(channel)
        label = f"{self.channels[channel]} · 通道 {number} · {start:%m-%d %H:%M:%S}–{end:%m-%d %H:%M:%S}"
        offset = int(self._part_progress.get(channel, (0, 1))[0] * 85)
        for attempt in range(len(self.RETRY_DELAYS) + 1):
            if self._cancel.is_set():
                return None
            if lost and lost.is_set():
                raise RuntimeError("录像机连接已变更，请重试")
            began = perf_counter()
            try:
                if self.center and self.center.channel_guard and not self.center.channel_guard(device, user, number):
                    raise PermissionError("通道未授权，已停止下载")
                handle = self.sdk.start_download_by_time(user, number, start, end, raw)
            except SDKError as exc:
                trace("SDK创建下载失败", task=self._tasks.get(channel), attempt=attempt+1,
                      code=f"0x{exc.error_code & 0xffffffff:08X}", category=exc.download_error.name,
                      ms=int((perf_counter()-began)*1000))
                timeout = exc.download_error is DownloadError.RECEIVE_TIMEOUT
                occupied = exc.download_error is DownloadError.CHANNEL_BUSY
                if not (timeout or occupied):
                    raise
                self.log_emitted.emit("WARN", f"{label} 第 {attempt+1} 次创建耗时 "
                                      f"{perf_counter()-began:.2f} 秒，{exc}")
                if self._cancel.is_set():
                    return None
                if lost and lost.is_set():
                    raise RuntimeError("录像机连接已变更，请重试") from exc
                if timeout and self.download_events is not None:
                    self.download_events.put(DownloadTimeout(device))
                if timeout and attempt == 1 and isinstance(device, str):
                    self.check_connection.emit(device, user)
                if attempt == len(self.RETRY_DELAYS):
                    tip = ("请检查设备在线状态、网络和录像机负载" if timeout else
                           "请检查其他客户端是否正在回放或下载该通道")
                    raise RuntimeError(f"{exc}，重试 {attempt} 次仍失败。{tip}") from exc
                # A failed SDK call may leave files. Never mix them into the next attempt.
                for path in (raw, *raw.parent.glob("recording_*.mp4")):
                    if path.is_file():
                        path.rename(path.with_name(f"failed-{attempt}-{path.name}"))
                if occupied and attempt == 1 and self.center is not None and channel not in self._releases:
                    release = PlaybackRelease((device, user, number))
                    self._releases[channel] = release
                    self.release_requested.emit(release)
                    deadline = perf_counter() + 5
                    while not release.ready.wait(.1) and perf_counter() < deadline:
                        if self._cancel.is_set() or (lost and lost.is_set()):
                            break
                delay = self.RETRY_DELAYS[attempt]
                reason = "设备响应超时" if timeout else "通道占用"
                status = f"{reason}，{delay} 秒后重试（{attempt+1}/{len(self.RETRY_DELAYS)}）"
                self._progress.emit(channel, offset, status)
                self.log_emitted.emit("INFO", f"{label} {status}")
                if lost is None:
                    self._cancel.wait(delay)
                else:
                    # Mixed exports can lose a single recorder without cancelling the batch.
                    deadline = perf_counter() + delay
                    while (remaining := deadline - perf_counter()) > 0:
                        if lost.is_set() or self._cancel.wait(min(.1, remaining)):
                            break
                continue
            trace("SDK创建下载成功", task=self._tasks.get(channel), attempt=attempt+1, ms=int((perf_counter()-began)*1000))
            self.log_emitted.emit("INFO", f"{label} 第 {attempt+1} 次创建下载成功，耗时 {perf_counter()-began:.2f} 秒")
            return handle

    def _download(self, channel: int, start: datetime, end: datetime, raw: Path) -> None:
        lost = self._lost.get(channel)
        device, user, number = (self.sources[channel][:3] if self.sources else
                                (self.device_id or id(self), self.user_id, channel))
        handle = self._start_download(channel, device, user, number, start, end, raw)
        if handle is None:
            return
        try:
            offset, fraction = self._part_progress.get(channel, (0, 1))
            last_position = -1
            completion = getattr(self.sdk, "download_completion", None)
            done = completion(handle) if callable(completion) else None
            last_size = 0
            next_scan = 0.0
            began = reported = last_progress = time.monotonic()
            samples = deque([(began, 0)])
            last_debug = began - 10
            while not self._cancel.is_set():
                if lost and lost.is_set():
                    raise RuntimeError("录像机连接已变更，请重试")
                percent = self.sdk.get_download_pos(handle)
                now = time.monotonic()
                if not 0 <= percent <= 100:
                    trace("SDK下载异常", task=self._tasks.get(channel), percent=percent, bytes=last_size)
                    raise RuntimeError("录像机返回下载错误或所选时段没有录像")
                size = last_size
                if now >= next_scan or percent == 100:
                    next_scan = now + 1.0
                    try:
                        size = max(last_size, _volume_bytes(raw))
                        samples.append((now, size))
                        while len(samples) > 2 and samples[1][0] <= now - 5:
                            samples.popleft()
                        if self.download_events is not None and size > last_size:
                            self.download_events.put(DownloadProgress(
                                device, size - last_size, self.log_emitted, self.channels[channel]))
                    except OSError:
                        pass  # Some SDKs lock the file while writing.
                    if percent < 100 and channel in self._sizes:
                        estimate, previous = self._sizes[channel]
                        self.space.check(self._tasks[channel], raw.parent, estimate, previous + size)
                if size > last_size:
                    last_size = size
                    last_progress = now
                changed = percent > last_position
                if changed:
                    last_position = percent
                    last_progress = now
                elif now - last_progress > 90:
                    raise TimeoutError("录像下载超时")
                if changed or now - reported >= 1 or now - last_debug >= 10:
                    elapsed = now - began
                    mb = size / 1048576
                    t0, b0 = samples[0]
                    t1, b1 = samples[-1]
                    recent = max(0, b1-b0) / 1048576 / (t1-t0) if t1 > t0 else 0
                    if now - last_debug >= 10 or percent == 100:
                        last_debug = now
                        trace("SDK下载", task=self._tasks.get(channel), percent=percent, bytes=last_size,
                              recent_mib_s=round(recent, 2), avg_mib_s=round(mb/elapsed, 2) if elapsed >= 1 else None,
                              idle=int(now-last_progress), elapsed=int(elapsed))
                    if percent == 100:
                        return
                    reported = now
                    progress = offset + fraction * percent / 100
                    text = f"下载 {progress:.0%}"
                    if size and elapsed >= 1:
                        prefix = "本段" if fraction < 1 else ""
                        text += f" · {prefix}{mb:.1f} MiB · {recent:.1f} MiB/s（平均 {mb/elapsed:.1f}）"
                    if percent and elapsed >= 2:
                        remaining = int(elapsed * (1 - progress) / (fraction * percent / 100))
                        text += f" · 预计剩余 {remaining//60} 分 {remaining%60} 秒"
                    self._progress.emit(channel, int(progress * 85), text)
                delay = 0.12 if percent >= 95 else 0.35
                if isinstance(done, threading.Event):
                    # Native completion wakes the poll immediately. Re-read the
                    # result through the router before accepting the transfer.
                    deadline = time.monotonic() + delay
                    while not self._cancel.is_set() and not (lost and lost.is_set()):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or done.wait(min(remaining, .05)):
                            break
                else:
                    self._cancel.wait(delay)
        finally:
            try:
                self.sdk.stop_download(handle)
            except Exception as exc:
                raise DownloadStopError(f"未确认下载停止，请断开设备后重试：{exc}") from exc
