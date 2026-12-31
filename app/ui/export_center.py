from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from app.export_queue import ExportQueue
from app.export_checkpoint import archived_export, recording_format
from app.ffmpeg_helper import remux_to_mp4

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

from app.ui.export_dialog import ExportDialog


class RecoveryDialog(ExportDialog):
    """A local publication job. Never pass the archive to download staging cleanup."""

    publish_only = True

    def __init__(self, folder, center):
        self.archive = folder
        stem = re.sub(r"\.[a-f0-9]{8}$", "", folder.stem, flags=re.I)
        match = re.search(r"(\d{8}_\d{6})-(\d{8}_\d{6})(?:_\d+)?$", stem)
        self.expected = None
        archive = archived_export(folder)
        self.plan = archive.plan if archive else None
        self.vendor = archive.vendor if archive else None
        if not self.vendor:
            # Legacy archives can lack a vendor. Generic PS/MP4 is ambiguous.
            self.vendor = {"dhav": "dahua", "imkh": "hikvision"}.get(recording_format(folder))
        start = datetime.now()
        end = start + timedelta(seconds=1)
        if archive:
            start, end = archive.start, archive.end
            self.expected = archive.plan.expected
        elif match:
            start, end = (datetime.strptime(s, "%Y%m%d_%H%M%S") for s in match.groups())
            self.expected = (end - start).total_seconds()
        self.interval = start, end
        super().__init__(None, -1, 0, "重新封装 · " + stem, start, end, folder.parent, center)
        self.center = center
        self.setWindowTitle("重新封装录像分片")
        self.target = folder.parent / (stem + "_恢复.mp4")
        self.path_edit.setText(str(self.target))
        self.path_edit.setReadOnly(True)
        self.browse_button.hide()
        self.export_button.setText("重新封装")
        self.selection_info.setText(folder.name)
        self.split.hide()
        self.deep_check.hide()
        for editor in (self.start_edit, self.end_edit):
            editor.hide()
            for label in self.findChildren(QLabel):
                if label.buddy() is editor:
                    label.hide()

    def _start_export(self):
        if self._running:
            return
        self._cancel.clear()
        self._percent = {0: 0}
        self._set_running(True)
        self.progress.show()
        self.progress.setValue(0)
        self.center.submit(self, *self.interval, {0: self.target}, False)

    def _publish(self, channel, raw, path, overwrite):
        started = perf_counter()
        parts = self._extra_parts(self.archive)
        temp = path.with_name(f".recovery-{uuid4().hex}.mp4")

        def log(message):
            self.log_emitted.emit("INFO", f"{self.archive.name} {message}")
            self._progress.emit(0, max(50, self._percent.get(0, 0)), message)

        try:
            size = sum(p.stat().st_size for p in (self.archive / "recording.mp4", *parts))
            self.space.check(temp, path.parent, size, size, complete=True)
            ok, detail = remux_to_mp4(self.archive / "recording.mp4", temp, parts=parts,
                                      cancelled=self._cancel.is_set, log_cb=log,
                                      verify_frame=True, vendor=self.vendor, expected_seconds=self.expected, task=temp.stem[-12:],
                                      requested_seconds=self.plan.requested if self.plan else self.expected,
                                      slice_seconds=self.plan.lengths if self.plan else (),
                                      progress=lambda pct, msg: self._progress.emit(0, pct, msg))
            if self._cancel.is_set():
                return None, "已取消导出"
            if not ok:
                return None, detail
            index = 1
            while not self._cancel.is_set():
                candidate = path if index == 1 else path.with_stem(f"{path.stem}_{index}")
                try:
                    temp.rename(candidate)
                    return candidate, f"{detail}，耗时 {perf_counter()-started:.1f} 秒，原分片已保留"
                except FileExistsError:
                    index += 1
            return None, "已取消导出"
        finally:
            self.space.release(temp)
            temp.unlink(missing_ok=True)


class ExportCenter(QDialog):
    """One shared download budget and publisher per login."""

    count_changed = Signal(int)
    saved = Signal(object)
    exit_ready = Signal()
    log_emitted = Signal(str, str)

    def __init__(self, manager, parent):
        super().__init__(parent)
        self.setWindowTitle("下载任务")
        self.resize(820, 390)
        self.manager = manager
        self.export_directory = Path.cwd
        self.allowed = True
        self.channel_guard = None
        self._queue = ExportQueue()
        self._tasks: dict[ExportDialog, QTreeWidgetItem] = {}
        self._minimized = None
        self._closing = False
        self.cancel_exit = QPushButton("已设置下载完成后退出 · 点击取消自动退出")
        self.cancel_exit.hide()
        self.cancel_exit.clicked.connect(self.cancel_exit.hide)
        layout = QVBoxLayout(self)
        layout.addWidget(self.cancel_exit)
        self.list = QTreeWidget()
        self.list.setRootIsDecorated(False)
        self.list.setHeaderLabels(["录像通道", "录像时段", "进度", "状态"])
        for col in (1, 2):
            self.list.header().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.list.setColumnWidth(0, 180)
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.details = QPushButton("详情 / 重试")
        self.cancel = QPushButton("取消任务")
        self.folder = QPushButton("打开目录")
        self.recover_button = QPushButton("重新封装分片…")
        for button, action in ((self.recover_button, self._recover),
                               (self.details, self._details), (self.cancel, self._cancel),
                               (self.folder, self._folder), (QPushButton("清除已结束"), self._clear),
                               (QPushButton("关闭"), self.hide)):
            button.clicked.connect(action)
            row.addWidget(button)
        layout.addLayout(row)
        self.list.currentItemChanged.connect(self._buttons)
        self.list.itemDoubleClicked.connect(self._details)
        self.manager.device_updated.connect(self._device_changed)
        self._buttons()

    def set_allowed(self, allowed):
        self.allowed = allowed
        if not allowed:
            self.hide()
            for job in self._tasks:
                job.hide()

    def _recover(self):
        if self.channel_guard or not self.allowed:
            return
        selected = QFileDialog.getExistingDirectory(self, "选择保留的 .parts 目录", str(self.export_directory()))
        if not selected:
            return
        folder = Path(selected)
        if folder.suffix.lower() != ".parts" or not (folder / "recording.mp4").is_file():
            QMessageBox.warning(self, "无法重新封装", "请选择包含 recording.mp4 的 .parts 目录。")
            return
        try:
            job = RecoveryDialog(folder, self)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法重新封装", str(exc))
            return
        job.log_emitted.connect(self.log_emitted)
        job._start_export()

    def _current(self):
        item = self.list.currentItem()
        return next((job for job, row in self._tasks.items() if row is item), None)

    def _buttons(self):
        job = self._current()
        self.details.setEnabled(job is not None)
        self.cancel.setEnabled(bool(job and job._running and not job._cancel.is_set()))
        self.folder.setEnabled(job is not None)

    def _details(self):
        if not self.allowed:
            return
        if job := self._current():
            if job is self._minimized:
                self._minimized = None
            job.showNormal()
            job.raise_()
            job.activateWindow()

    def contains(self, job):
        return job in self._tasks

    def minimize_job(self, job):
        if self._closing:
            return
        if job.future is None:
            item = self._register(job)
            start = job.start_edit.dateTime().toPython()
            end = job.end_edit.dateTime().toPython()
            item.setText(0, next(iter(job.channels.values())))
            item.setText(1, f"{start:%m-%d %H:%M:%S} – {end:%m-%d %H:%M:%S}")
            item.setText(2, "—")
            item.setText(3, "待导出 · 双击继续编辑")
        self._minimized = job
        self.list.setCurrentItem(self._tasks[job])
        job.hide()
        self.hide()

    def show_tasks(self):
        if not self.allowed:
            return
        if self._closing:
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if self._minimized is not None:
            self.list.setCurrentItem(self._tasks[self._minimized])
            self._details()

    def _folder(self):
        if not self.allowed:
            return
        if job := self._current():
            directory = job.destination
            if directory.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _cancel(self):
        if not self.allowed:
            return
        if job := self._current():
            job.cancel_task()

    def _clear(self):
        if not self.allowed:
            return
        for job, item in tuple(self._tasks.items()):
            if job.future is not None and not job._running and job.isHidden():
                self._remove(job)
        self._buttons()

    def _remove(self, job):
        if self._minimized is job:
            self._minimized = None
        item = self._tasks.pop(job)
        self.list.takeTopLevelItem(self.list.indexOfTopLevelItem(item))
        job.deleteLater()

    def _discard_draft(self):
        job = self.sender()
        if job in self._tasks and job.future is None:
            self._remove(job)

    def _device_changed(self, device_id):
        session = self.manager.get_session(device_id)
        for job in self._tasks:
            if job.sources and job._running:
                for key, lost in job._lost.items():
                    device, user, *_ = job.sources[key]
                    if device == device_id and (session.status != "online" or session.user_id != user):
                        lost.set()
            elif job.device_id == device_id and job._running and session.user_id != job.user_id:
                job.cancel_task()

    def set_limit(self, count):
        self._queue.set_limit(count)

    def _register(self, job):
        if job not in self._tasks:
            self._tasks[job] = QTreeWidgetItem(self.list)
            job.changed.connect(self._update)
            job.completed.connect(self._completed)
            job.rejected.connect(self._discard_draft)
        return self._tasks[job]

    def submit(self, job, start, end, jobs, overwrite):
        if not self.allowed:
            return
        if self.channel_guard:
            for key in jobs:
                source = job.sources[key][:3] if job.sources else (job.device_id, job.user_id, key)
                if not self.channel_guard(*source):
                    job._set_running(False)
                    job._show_status("通道未授权，已停止导出")
                    return
        item = self._register(job)
        title = job.channels[next(iter(jobs))]
        item.setText(0, title if len(jobs) == 1 else f"{title} 等 {len(jobs)} 路")
        item.setToolTip(0, "\n".join(job.channels[ch] for ch in jobs))
        local = isinstance(job, RecoveryDialog)
        item.setText(1, "本地分片" if local else f"{start:%m-%d %H:%M:%S} – {end:%m-%d %H:%M:%S}")
        self.list.setCurrentItem(item)
        job._show_status("等待重新封装" if local else "等待下载")
        self.log_emitted.emit("INFO", f"提交{item.text(3)}任务 · {len(jobs)} 路 · {item.text(1)}")
        job.future = self._queue.submit(job, start, end, jobs, overwrite)
        self._update(job)

    def _update(self, job):
        if self._closing or job not in self._tasks:
            return
        item = self._tasks[job]
        item.setText(2, f"{max(0, job.progress.value())}%")
        item.setText(3, job.status.text())
        item.setToolTip(3, job.status.text())
        self.count_changed.emit(sum(task._running for task in self._tasks))
        self._buttons()

    def request_exit(self):
        if not self.allowed:
            return
        if self.has_active_tasks():
            self.cancel_exit.show()
        else:
            self.showNormal()

    def _completed(self, job):
        if not self._closing and job.output_path:
            self.saved.emit(job.destination)
        self._update(job)
        if self._closing or self.cancel_exit.isHidden():
            return
        if not job.completed_ok:
            self.cancel_exit.hide()
            if self.allowed:
                self.showNormal()
                self.raise_()
        elif not self.has_active_tasks():
            self.cancel_exit.hide()
            self.exit_ready.emit()

    def has_active_tasks(self) -> bool:
        return any(task._running for task in self._tasks)

    def begin_shutdown(self):
        self._closing = True
        for job in self._tasks:
            job.cancel_task()
            job.hide()
        self.hide()

    def finish_shutdown(self):
        self._queue.shutdown()

    def shutdown(self):
        self.begin_shutdown()
        self.finish_shutdown()
