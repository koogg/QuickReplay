"""Local account login and channel permissions."""
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout,
)

from app.config import Viewer, client_config
from app.permissions import LABELS, Level
from app.security import hash_password, verify_password, account_password_error


def password_field():
    field = QLineEdit()
    field.setEchoMode(QLineEdit.EchoMode.Password)
    return field


def buttons(dialog, layout, text, submit):
    row = QHBoxLayout()
    layout.addLayout(row)
    row.addStretch()
    cancel = QPushButton("取消")
    cancel.clicked.connect(dialog.reject)
    row.addWidget(cancel)
    save = QPushButton(text)
    save.setDefault(True)
    save.clicked.connect(submit)
    row.addWidget(save)


class AccountLogin(QDialog):
    def __init__(self, cfg, parent=None, *, audit=None):
        super().__init__(parent)
        self.audit = audit or (lambda *_: None)
        self.cfg = cfg
        self.identity = ""
        self.client = None
        self.setWindowTitle("登录 QuickReplay")
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText("管理员请输入 admin")
        if not cfg.viewers:
            self.name.setText("admin")
        self.password = password_field()
        form.addRow("账号", self.name)
        form.addRow("密码", self.password)
        layout.addLayout(form)
        self.message = QLabel()
        layout.addWidget(self.message)
        buttons(self, layout, "登录", self.submit)
        if not cfg.viewers:
            self.password.setFocus()

    def submit(self):
        name = self.name.text().strip().casefold()
        password = self.password.text()
        self.password.clear()
        admin = name in ("admin", "管理员")
        user = next((u for u in self.cfg.viewers if u.name.casefold() == name), None)
        stored = user.password_hash if user and not admin else self.cfg.manage_password
        if not verify_password(password, stored) or not (admin or (user and user.enabled)):
            self.audit("WARN", "账号登录被拒绝")
            self.message.setText("账号或密码错误，或账号已停用。")
            self.password.setFocus()
            return
        if admin:
            self.identity = "admin"
        else:
            try:
                client_config(self.cfg, user)
            except ValueError as exc:
                self.audit("WARN", f"主界面登录被拒绝 · 账号 ID={user.id!r}")
                self.message.setText(str(exc))
                return
            self.client = user
            self.identity = user.id
            self.audit("INFO", f"主界面登录 · 账号 ID={user.id!r} · {LABELS[user.level]}")
        self.audit("INFO", f"账号登录成功 · ID={self.identity!r}")
        self.accept()


class ViewerEditor(QDialog):
    def __init__(self, parent, user):
        super().__init__(parent)
        self.user = user
        self.setWindowTitle("编辑账号" if user else "新增账号")
        self.resize(550, 560)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(user.name if user else "")
        self.name.setMaxLength(64)
        self.password = password_field()
        self.confirm = password_field()
        self.password.setPlaceholderText("留空保留原密码" if user else "至少 8 个字符")
        self.level = QComboBox()
        for i, label in enumerate(LABELS):
            self.level.addItem(label, i)
        self.level.setCurrentIndex(self.level.findData(user.level if user else 0))
        form.addRow("登录权限", self.level)
        self.enabled = QCheckBox("允许登录")
        self.enabled.setChecked(not user or user.enabled)
        for label, widget in (("账号", self.name), ("密码", self.password),
                              ("确认密码", self.confirm), ("状态", self.enabled)):
            form.addRow(label, widget)
        layout.addLayout(form)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.startup = QComboBox()
        self.startup.addItem("跟随软件设置", "")
        for view in parent.cfg.views:
            self.startup.addItem(view.name, view.id)
        if user:
            self.startup.setCurrentIndex(max(0, self.startup.findData(user.startup_view)))
        self.startup.setToolTip("账号保存个人画面后优先使用个人画面。方案不会自动授予通道权限。")
        form.addRow("默认登录画面", self.startup)
        devices = {d.id: d for d in parent.cfg.devices}
        self.connect_all = QPushButton("全部连接并展开")
        self.connect_all.clicked.connect(self._expand_all)
        layout.addWidget(self.connect_all)
        self.devices = QTreeWidget()
        self.devices.setHeaderLabels(["设备 / 通道名称", "状态 / SDK 通道号"])
        self.devices.setColumnWidth(0, 320)
        layout.addWidget(self.devices)
        self.direct = {}
        self.roots = {}
        self.manager = parent.manager
        self.by_id = devices
        self.pending = set()
        self.selected = set(user.channels if user else ())
        for dev in devices.values():
            root = QTreeWidgetItem(self.devices, [dev.display_name])
            root.setData(0, Qt.ItemDataRole.UserRole, dev.id)
            root.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            self.roots[dev.id] = root
            self._refresh_device(dev.id)
            if root.childCount():
                root.setExpanded(True)
        self.devices.itemExpanded.connect(self._expand_device)
        self.devices.itemClicked.connect(self._click_status)
        if self.manager:
            self.manager.device_updated.connect(self._refresh_device)
        self.level.currentIndexChanged.connect(self.show_scope)
        self.show_scope()
        buttons(self, layout, "确定", self.submit)

    def _click_status(self, row, column):
        if column == 1 and row.parent() is None:
            if row.isExpanded():
                self._expand_device(row)
            else:
                row.setExpanded(True)

    def _expand_all(self):
        for root in self.roots.values():
            if root.isExpanded():
                self._expand_device(root)
            else:
                root.setExpanded(True)

    def _expand_device(self, root):
        if root.parent() or not self.manager or not 0 <= self.level.currentData() < Level.ADMIN:
            return
        key = root.data(0, Qt.ItemDataRole.UserRole)
        dev = self.by_id[key]
        session = self.manager.get_session(key)
        if not dev.enabled or key in self.pending or session.status in ("connecting", "online"):
            return
        self.pending.add(key)
        root.setText(1, "连接中…")
        self.manager.connect_device(dev)

    def _refresh_device(self, key):
        root = self.roots.get(key)
        if root is None:
            return
        dev = self.by_id[key]
        session = self.manager.get_session(key) if self.manager else None
        status = session.status if session else "offline"
        expand = key in self.pending and status == "online"
        if status in ("online", "error", "offline"):
            self.pending.discard(key)
        known = {ch.channel_no: ch.name for ch in session.channels} if session else {}
        saved = {n for device, n in self.selected if device == key}
        with QSignalBlocker(self.devices):
            root.setToolTip(1, session.error_message if session else "")
            if not dev.enabled:
                root.setText(1, "设备已停用")
            elif status == "online":
                root.setText(1, f"在线 · {len(known)} 路")
            elif status == "connecting":
                root.setText(1, "连接中…")
            elif status == "error":
                root.setText(1, "连接失败 · 点击重试")
            else:
                root.setText(1, "展开连接" if self.manager else "未连接")
            # Keep unsaved changes through login, name refresh and reconnect.
            for i in reversed(range(root.childCount())):
                row = root.child(i)
                number = row.data(0, Qt.ItemDataRole.UserRole)
                if number not in known and number not in saved and row.checkState(0) != Qt.CheckState.Checked:
                    root.takeChild(i)
                    self.direct.pop((key, number), None)
                elif number not in known:
                    row.setText(0, "未返回此通道（可撤销授权）")
            for number in sorted(saved | known.keys()):
                pair = key, number
                row = self.direct.get(pair)
                if row is None:
                    row = QTreeWidgetItem(root, ["", str(number)])
                    row.setData(0, Qt.ItemDataRole.UserRole, number)
                    row.setCheckState(0, Qt.CheckState.Checked if number in saved else Qt.CheckState.Unchecked)
                    self.direct[pair] = row
                row.setText(0, known.get(number, "未返回此通道（可撤销授权）"))
            if root.childCount():
                root.setFlags(root.flags() | Qt.ItemFlag.ItemIsAutoTristate)
                root.setData(0, Qt.ItemDataRole.CheckStateRole, root.checkState(0))
            else:
                root.setData(0, Qt.ItemDataRole.CheckStateRole, None)
            if expand:
                root.setExpanded(True)

    def show_scope(self):
        level = self.level.currentData()
        self.startup.setEnabled(level != Level.ADMIN)
        self.devices.setVisible(0 <= level < Level.ADMIN)
        self.connect_all.setVisible(self.manager is not None and 0 <= level < Level.ADMIN)
        if level == Level.ADMIN:
            self.hint.setText("完整管理可访问全部设备、配置和账号，无通道限制。")
        else:
            self.hint.setText("展开设备或点击状态列可连接并读取通道。勾选设备可全选当前列表，新增通道须另行授权。")

    def submit(self):
        name = self.name.text().strip()
        parent = self.parentWidget()
        if not name or name.casefold() in {"管理员", "admin", *(
                u.name.casefold() for u in parent.users if u != self.user)}:
            QMessageBox.warning(self, "账号", "账号不能为空、重复或与管理员同名。")
            return
        password = self.password.text()
        if not self.user or password or self.confirm.text():
            error = account_password_error(password, self.confirm.text(), [parent.cfg.manage_password])
            if error:
                QMessageBox.warning(self, "账号", error)
                return
            digest = hash_password(password)
        else:
            digest = self.user.password_hash
        level = self.level.currentData()
        channels = tuple(k for k, row in self.direct.items() if row.checkState(0) == Qt.CheckState.Checked)
        if level == Level.ADMIN and (not self.user or self.user.level != level):
            if QMessageBox.question(self, "授予完整管理", "允许此账号管理全部设备、密码和账号？",
                                    defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        if self.enabled.isChecked() and 0 <= level < Level.ADMIN and not channels:
            QMessageBox.warning(self, "账号授权", "请至少选择一个通道。")
            return
        startup = self.startup.currentData() if level != Level.ADMIN else ""
        if startup and self.enabled.isChecked():
            view = parent.cfg.collection(startup)
            if not any((c.device_id, c.channel_no) in channels for c in view.channels):
                QMessageBox.warning(self, "默认登录画面", "请授权方案中的至少一个通道，或更换登录画面方案。")
                return
        self.user = Viewer(self.user.id if self.user else uuid4().hex, name, digest, self.enabled.isChecked(),
                           (), level, channels if level != Level.ADMIN else (), startup)
        self.accept()


class ViewerManager(QDialog):
    def __init__(self, cfg, parent):
        super().__init__(parent)
        self.cfg = cfg
        self.manager = getattr(parent.parentWidget(), "device_manager", None) if parent else None
        self.users = list(cfg.viewers)
        self.resize(530, 380)
        self.setWindowTitle("账号与通道授权")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("按账号分配权限和登录画面方案。完整管理可操作全部设备。"))
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda *_: self.edit("edit"))
        layout.addWidget(self.list)
        row = QHBoxLayout()
        layout.addLayout(row)
        for title, key in (("新增", "new"), ("编辑与授权", "edit"), ("删除", "delete")):
            button = QPushButton(title)
            button.clicked.connect(lambda _, k=key: self.edit(k))
            row.addWidget(button)
        preview = QPushButton("预览所选账号")
        preview.clicked.connect(self.preview)
        row.addWidget(preview)
        buttons(self, layout, "确认草稿", self.accept)
        self.refresh(0)

    def preview(self):
        index = self.list.currentRow()
        if index < 0:
            return
        cfg = replace(self.cfg, viewers=tuple(self.users))
        user = self.users[index]
        names = {d.id: d.display_name for d in cfg.devices}
        scope = "全部设备" if user.level == Level.ADMIN else "\n".join(
            f"{names.get(key, '已移除')} · SDK {number}" for key, number in user.channels)
        QMessageBox.information(self, LABELS[user.level], scope or "未授权通道")


    def refresh(self, index):
        self.list.clear()
        for user in self.users:
            state = "启用" if user.enabled else "停用"
            scope = ("完整管理 · 全部设备" if user.level == Level.ADMIN else
                     f"{LABELS[user.level]} · {len(user.channels)} 路")
            self.list.addItem(f"{user.name}    {state}    {scope}")
        self.list.setCurrentRow(min(index, len(self.users)-1))

    def edit(self, key):
        i = self.list.currentRow()
        if i < 0 and key != "new":
            return
        if key == "delete":
            if QMessageBox.question(self, "删除账号", "确定删除选中的账号及其全部授权？") != QMessageBox.StandardButton.Yes:
                return
            self.users.pop(i)
        else:
            editor = ViewerEditor(self, None if key == "new" else self.users[i])
            accepted = editor.exec()
            editor.deleteLater()
            if not accepted:
                return
            if key == "new":
                i = len(self.users)
                self.users.append(editor.user)
            else:
                self.users[i] = editor.user
        self.refresh(i)
