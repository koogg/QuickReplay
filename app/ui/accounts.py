"""Local, named viewer sessions. Only the built-in administrator gets the client."""
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout,
)

from app.config import Viewer, permitted_walls
from app.security import hash_password, verify_password, wall_password_error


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
        self.wall = None
        self.identity = ""
        self.setWindowTitle("登录 QuickReplay")
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit()
        self.name.setPlaceholderText("管理员请输入 admin")
        self.password = password_field()
        form.addRow("账号", self.name)
        form.addRow("密码", self.password)
        layout.addLayout(form)
        self.message = QLabel()
        layout.addWidget(self.message)
        buttons(self, layout, "登录", self.submit)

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
            walls = permitted_walls(self.cfg, user)
            if not walls:
                self.audit("WARN", f"无可用通道 · 账号 ID={user.id!r}")
                self.message.setText("没有可查看的通道，请联系管理员。")
                return
            index = 0
            if len(walls) > 1:
                names = [w.name for w in walls]
                choice, ok = QInputDialog.getItem(self, "授权大屏", "选择要查看的大屏", names, 0, False)
                if not ok:
                    return
                index = names.index(choice)
            self.wall = walls[index]
            self.identity = user.id
        self.audit("INFO", f"账号登录成功 · ID={self.identity!r} · 大屏={getattr(self.wall, 'id', None)!r}")
        self.accept()


class ViewerEditor(QDialog):
    def __init__(self, parent, user):
        super().__init__(parent)
        self.user = user
        self.setWindowTitle("编辑查看账号" if user else "新增查看账号")
        self.resize(550, 560)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(user.name if user else "")
        self.name.setMaxLength(64)
        self.password = password_field()
        self.confirm = password_field()
        self.password.setPlaceholderText("留空保留原密码" if user else "至少 8 个字符")
        self.enabled = QCheckBox("允许登录")
        self.enabled.setChecked(not user or user.enabled)
        for label, widget in (("账号", self.name), ("密码", self.password),
                              ("确认密码", self.confirm), ("状态", self.enabled)):
            form.addRow(label, widget)
        layout.addLayout(form)
        layout.addWidget(QLabel("勾选大屏可全选当前通道。以后新增的通道需要重新授权。"))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["大屏 / 设备", "通道"])
        self.tree.setColumnWidth(0, 250)
        layout.addWidget(self.tree)
        self.rows = {}
        devices = {d.id: d for d in parent.cfg.devices}
        grants = set(user.grants) if user else set()
        for wall in parent.cfg.wall_layouts:
            root = QTreeWidgetItem(self.tree, [wall.name])
            root.setFlags(root.flags() | Qt.ItemFlag.ItemIsAutoTristate)
            root.setCheckState(0, Qt.CheckState.Unchecked)
            for ref in wall.channels:
                key = wall.id, ref.device_id, ref.channel_no
                dev = devices.get(ref.device_id)
                if not dev or key in self.rows:
                    continue
                label = dev.display_name + ("" if dev.enabled else "（停用）")
                row = QTreeWidgetItem(root, [label, f"{ref.channel_no} · {ref.label}"])
                row.setCheckState(0, Qt.CheckState.Checked if key in grants else Qt.CheckState.Unchecked)
                self.rows[key] = row
            if not root.childCount():
                root.setDisabled(True)
            root.setExpanded(True)
        buttons(self, layout, "确定", self.submit)

    def submit(self):
        name = self.name.text().strip()
        parent = self.parentWidget()
        if not name or name.casefold() in {"管理员", "admin", *(
                u.name.casefold() for u in parent.users if u != self.user)}:
            QMessageBox.warning(self, "查看账号", "账号不能为空、重复或与管理员同名。")
            return
        password = self.password.text()
        if not self.user or password or self.confirm.text():
            error = wall_password_error(password, self.confirm.text(), [parent.cfg.manage_password])
            if error:
                QMessageBox.warning(self, "查看账号", error)
                return
            digest = hash_password(password)
        else:
            digest = self.user.password_hash
        grants = tuple(k for k, row in self.rows.items() if row.checkState(0) == Qt.CheckState.Checked)
        self.user = Viewer(self.user.id if self.user else uuid4().hex, name, digest, self.enabled.isChecked(), grants)
        self.accept()


class ViewerManager(QDialog):
    def __init__(self, cfg, parent):
        super().__init__(parent)
        self.cfg = cfg
        self.users = list(cfg.viewers)
        self.resize(530, 380)
        self.setWindowTitle("查看账号与通道授权")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("查看者只可预览授权通道。没有授权的账号无法进入大屏。"))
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
        preview.setEnabled(hasattr(parent.parentWidget(), "device_manager"))
        preview.clicked.connect(self.preview)
        row.addWidget(preview)
        buttons(self, layout, "确认草稿", self.accept)
        self.refresh(0)

    def preview(self):
        from app.ui.wall_window import WallWindow
        index = self.list.currentRow()
        if index < 0:
            return
        cfg = replace(self.cfg, viewers=tuple(self.users))
        walls = permitted_walls(cfg, self.users[index])
        if not walls:
            QMessageBox.information(self, "查看账号", "账号已停用或没有可查看的通道。")
            return
        names = [wall.name for wall in walls]
        choice, ok = QInputDialog.getItem(self, "模拟查看", "选择已授权大屏", names, 0, False)
        if not ok:
            return
        manager = self.parentWidget().parentWidget().device_manager
        window = WallWindow(manager.sdk, cfg, walls[names.index(choice)], self, admin_manager=manager)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.setWindowModality(Qt.WindowModality.WindowModal)
        window.show()

    def refresh(self, index):
        self.list.clear()
        for user in self.users:
            state = "启用" if user.enabled else "停用"
            self.list.addItem(f"{user.name}    {state}    {len({g[0] for g in user.grants})} 个大屏 · {len(user.grants)} 项授权")
        self.list.setCurrentRow(min(index, len(self.users)-1))

    def edit(self, key):
        i = self.list.currentRow()
        if i < 0 and key != "new":
            return
        if key == "delete":
            if QMessageBox.question(self, "删除查看账号", "确定删除选中的账号及其全部授权？") != QMessageBox.StandardButton.Yes:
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
