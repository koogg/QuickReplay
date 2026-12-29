"""Main-window patrol uses the ordinary preview and its existing stream limits."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPushButton, QSpinBox, QVBoxLayout,
)


def sources(cfg):
    options = {}
    enabled = {d.id for d in cfg.devices if d.enabled}
    for dev in cfg.devices:
        options["device:" + dev.id] = ("设备 · " + dev.display_name, dev.enabled)
    for title, items in (("收藏", [cfg.collection("favorites"), *cfg.favorites]), ("方案", cfg.views)):
        for item in items:
            options["group:" + item.id] = (title + " · " + item.name,
                                         any(c.device_id in enabled for c in item.channels))
    return options


class PatrolDialog(QDialog):
    def __init__(self, win):
        super().__init__(win)
        self.setWindowTitle("监控轮巡设置")
        self.resize(480, 450)
        layout = QVBoxLayout(self)
        row = QHBoxLayout()
        row.addWidget(QLabel("每页停留"))
        self.seconds = QSpinBox()
        self.seconds.setRange(5, 3600)
        self.seconds.setSuffix(" 秒")
        self.seconds.setValue(win.config.patrol_seconds)
        row.addWidget(self.seconds)
        row.addStretch()
        layout.addLayout(row)
        note = QLabel("当前画面轮巡只使用上方间隔。跨设备轮巡按列表从上到下逐页播放勾选项，最后回到第一项。空组和停用设备自动跳过。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.items = QListWidget()
        layout.addWidget(self.items)
        options = sources(win.config)
        for key in dict.fromkeys((*win.config.patrol_targets, *options)):
            if key not in options:
                continue
            title, available = options[key]
            item = QListWidgetItem(title if available else title + "（暂不可用）", self.items)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setCheckState(Qt.CheckState.Checked if key in win.config.patrol_targets else Qt.CheckState.Unchecked)
        row = QHBoxLayout()
        layout.addLayout(row)
        for title, step in (("上移", -1), ("下移", 1)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, delta=step: self.move_row(delta))
            row.addWidget(button)
        row.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        save = QPushButton("保存")
        save.setDefault(True)
        save.clicked.connect(self.accept)
        row.addWidget(save)

    def move_row(self, delta):
        i = self.items.currentRow()
        if i >= 0 and 0 <= i + delta < self.items.count():
            self.items.insertItem(i + delta, self.items.takeItem(i))
            self.items.setCurrentRow(i + delta)

    def route(self):
        return tuple(item.data(Qt.ItemDataRole.UserRole) for i in range(self.items.count())
                     if (item := self.items.item(i)).checkState() == Qt.CheckState.Checked)


class Patrol:
    def __init__(self, win, toolbar):
        self.win = win
        self.timer = QTimer(win, interval=win.config.patrol_seconds * 1000)
        self.timer.timeout.connect(self.tick)
        self.mode = ""
        self.index = 0
        self.switching = False
        self.button = QPushButton("轮巡")
        self.menu = QMenu(self.button)
        self.button.setMenu(self.menu)
        toolbar.addWidget(self.button)
        self.pages = self.menu.addAction("当前画面逐页轮巡", self.start_pages)
        self.route_action = self.menu.addAction("按指定顺序轮巡", self.start_route)
        self.pause = self.menu.addAction("暂停轮巡", self.toggle)
        self.end = self.menu.addAction("停止轮巡", self.stop)
        self.menu.addSeparator()
        self.settings_action = self.menu.addAction("轮巡设置…", self.configure)
        self.menu.aboutToShow.connect(self.refresh)
        self.refresh()

    def refresh(self):
        active = self.timer.isActive()
        self.button.setText(("轮巡中" if active else "已暂停") if self.mode else "轮巡")
        seconds = self.timer.interval() // 1000 if self.mode else self.win.config.patrol_seconds
        self.button.setToolTip(f"每页停留 {seconds} 秒，右侧菜单可调整顺序")
        self.pause.setText("暂停轮巡" if active else "继续轮巡")
        self.pause.setEnabled(bool(self.mode))
        self.end.setEnabled(bool(self.mode))
        self.pages.setEnabled(self.win.video_grid.total_pages() > 1)

    def configure(self):
        if not self.win._require_manage_password():
            return False
        dialog = PatrolDialog(self.win)
        accepted = dialog.exec()
        seconds, keys = dialog.seconds.value(), dialog.route()
        dialog.deleteLater()
        if not accepted or not self.win._commit_settings(patrol_seconds=seconds, patrol_targets=keys):
            return False
        self.stop()
        self.timer.setInterval(seconds * 1000)
        return True

    def stop(self):
        if self.switching:
            return
        self.timer.stop()
        self.mode = ""
        self.refresh()

    def toggle(self):
        if not self.mode:
            self.start_pages()
        elif self.timer.isActive():
            self.timer.stop()
        else:
            self.timer.start()
        self.refresh()

    def start_pages(self):
        if self.win.video_grid.total_pages() > 1:
            self.mode = "pages"
            view = self.win.views.current
            seconds = (view and view.rotation_seconds) or self.win.config.patrol_seconds
            self.timer.start(seconds * 1000)
            self.refresh()

    def start_route(self):
        if not self.win.config.patrol_targets and not self.configure():
            return
        if not self.win.config.patrol_targets:
            QMessageBox.information(self.win, "监控轮巡", "请在轮巡设置中勾选至少一项。")
            return
        options = sources(self.win.config)
        if not any(options.get(key, ("", False))[1] for key in self.win.config.patrol_targets):
            QMessageBox.information(self.win, "监控轮巡", "没有可用目标，请检查轮巡设置。")
            return
        if not self.win.views.can_leave():
            return
        self.timer.setInterval(self.win.config.patrol_seconds * 1000)
        self.mode = "route"
        self.index = -1
        self.advance()
        if self.mode:
            self.timer.start()
        self.refresh()

    def advance(self):
        win = self.win
        keys = win.config.patrol_targets
        previous = self.index
        options = sources(win.config)
        for _ in keys:
            self.index = (self.index + 1) % len(keys)
            key = keys[self.index]
            if not options.get(key, ("", False))[1]:
                continue
            if self.index == previous:
                if win.video_grid.total_pages() > 1:
                    win.video_grid.next_page()
                else:
                    self.stop()
                    win._append_log("INFO", "仅剩一个可用页面，已停止轮巡")
                return
            kind, ident = key.split(":", 1)
            self.switching = True
            try:
                if kind == "device":
                    same = win._active_device_id == ident
                    win._activate_device(win._find_device(ident))
                    if same:
                        win._refresh_preview(reset_page=True)
                else:
                    win.views.open(win.config.collection(ident), remember=False)
            finally:
                self.switching = False
            return
        self.stop()
        win._append_log("WARN", "轮巡已停止，所选设备、收藏组和方案均不可用")

    def tick(self):
        win = self.win
        grid = win.video_grid
        if not self.timer.isActive() or win._closing:
            return
        if win.workspace_stack.currentIndex() != 0 or (self.mode == "route" and win.views.dirty):
            self.stop()
            return
        if (win.isMinimized() or not win.isVisible() or grid.is_zoomed or
                QApplication.activePopupWidget() or QApplication.activeModalWidget()):
            return
        if self.mode == "route" and grid.current_page + 1 >= grid.total_pages():
            self.advance()
        elif grid.total_pages() > 1:
            grid.next_page()
        else:
            self.stop()
