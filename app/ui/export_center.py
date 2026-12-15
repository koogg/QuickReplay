from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)

from app.ui.export_dialog import ExportDialog


class ExportCenter(QDialog):
    """One FIFO per login. Each batch retains its own bounded download/remux pools."""

    count_changed = Signal(int)
    saved = Signal(object)

    def __init__(self, manager, parent):
        super().__init__(parent)
        self.setWindowTitle("下载任务")
        self.resize(820, 390)
        self.manager = manager
        self._queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="export-queue")
        self._tasks: dict[ExportDialog, QTreeWidgetItem] = {}
        self._closing = False
        layout = QVBoxLayout(self)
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
        for button, action in ((self.details, self._details), (self.cancel, self._cancel),
                               (self.folder, self._folder), (QPushButton("清除已结束"), self._clear),
                               (QPushButton("关闭"), self.hide)):
            button.clicked.connect(action)
            row.addWidget(button)
        layout.addLayout(row)
        self.list.currentItemChanged.connect(self._buttons)
        self.list.itemDoubleClicked.connect(self._details)
        self.manager.device_updated.connect(self._device_changed)
        self._buttons()

    def _current(self):
        item = self.list.currentItem()
        return next((job for job, row in self._tasks.items() if row is item), None)

    def _buttons(self):
        job = self._current()
        self.details.setEnabled(job is not None)
        self.cancel.setEnabled(bool(job and job._running and not job._cancel.is_set()))
        self.folder.setEnabled(job is not None)

    def _details(self):
        if job := self._current():
            job.showNormal()
            job.raise_()
            job.activateWindow()

    def _folder(self):
        if job := self._current():
            directory = job.output_path.parent if job.output_path else job.destination
            if directory.is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _cancel(self):
        if job := self._current():
            job.cancel_task()

    def _clear(self):
        for job, item in tuple(self._tasks.items()):
            if not job._running and not job.isVisible():
                del self._tasks[job]
                self.list.takeTopLevelItem(self.list.indexOfTopLevelItem(item))
                job.deleteLater()
        self._buttons()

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

    def submit(self, job, start, end, jobs, overwrite):
        if job not in self._tasks:
            self._tasks[job] = QTreeWidgetItem(self.list)
            job.changed.connect(self._update)
            job.completed.connect(self._completed)
        item = self._tasks[job]
        title = job.channels[next(iter(jobs))]
        item.setText(0, title if len(jobs) == 1 else f"{title} 等 {len(jobs)} 路")
        item.setToolTip(0, "\n".join(job.channels[ch] for ch in jobs))
        item.setText(1, f"{start:%m-%d %H:%M:%S} – {end:%m-%d %H:%M:%S}")
        self.list.setCurrentItem(item)
        job._show_status("等待下载")
        job.future = self._queue.submit(job._run, start, end, jobs, overwrite)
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

    def _completed(self, job):
        if not self._closing and job.output_path:
            self.saved.emit(job.output_path)
        self._update(job)

    def has_active_tasks(self) -> bool:
        return any(task._running for task in self._tasks)

    def shutdown(self):
        self._closing = True
        for job in self._tasks:
            job.cancel_task()
            job.hide()
        self._queue.shutdown(wait=True, cancel_futures=True)
        self.hide()
