"""Review hidden channels, including offline devices, without opening streams."""
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout,
)


class HiddenChannelsDialog(QDialog):
    def __init__(self, win):
        super().__init__(win)
        self.setWindowTitle("隐藏通道")
        self.resize(680, 460)
        root = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索设备、分组、通道号或名称")
        self.search.setClearButtonEnabled(True)
        root.addWidget(self.search)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["设备 / 通道", "所属分组", "通道号", "状态"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setAlternatingRowColors(True)
        root.addWidget(self.tree)
        self.rows = {}
        for dev in win.config.devices:
            if not dev.hidden_channels:
                continue
            session = win.device_manager.get_session(dev.id)
            channels = {ch.channel_no: ch for ch in session.channels}
            node = QTreeWidgetItem(self.tree, [dev.display_name, dev.group, f"{len(dev.hidden_channels)} 路"])
            node.setFlags(node.flags() | Qt.ItemFlag.ItemIsAutoTristate)
            node.setCheckState(0, Qt.CheckState.Unchecked)
            for number in sorted(dev.hidden_channels):
                ch = channels.get(number)
                label = dev.channel_label(ch) if ch else dev.channel_remarks.get(str(number)) or f"通道 {number}"
                state = ("已停用" if not dev.enabled else "未连接" if session.status != "online"
                         else "未知" if not ch or not ch.status_known else "在线" if ch.online else "离线")
                item = QTreeWidgetItem(node, [label, "", str(number), state])
                item.setCheckState(0, Qt.CheckState.Unchecked)
                self.rows[dev.id, number] = item
            node.setExpanded(True)
        footer = QHBoxLayout()
        self.summary = QLabel()
        footer.addWidget(self.summary, 1)
        select = QPushButton("全选当前结果")
        select.clicked.connect(self.select_visible)
        footer.addWidget(select)
        close = QPushButton("取消")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.restore = QPushButton("恢复勾选")
        self.restore.setProperty("accent", True)
        self.restore.clicked.connect(self.submit)
        footer.addWidget(self.restore)
        root.addLayout(footer)
        self.search.textChanged.connect(self.filter_rows)
        self.tree.itemChanged.connect(self.update_summary)
        self.filter_rows()

    def filter_rows(self):
        query = self.search.text().strip().casefold()
        with QSignalBlocker(self.tree):
            for i in range(self.tree.topLevelItemCount()):
                node = self.tree.topLevelItem(i)
                group = node.text(0) + " " + node.text(1)
                visible = False
                for j in range(node.childCount()):
                    item = node.child(j)
                    match = query in f"{group} {item.text(0)} {item.text(2)}".casefold()
                    item.setHidden(not match)
                    visible |= match
                node.setHidden(not visible)
                # A filtered parent must not tick children excluded from the results.
                node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable if query
                              else node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        self.update_summary()

    def select_visible(self):
        with QSignalBlocker(self.tree):
            for item in self.rows.values():
                if not item.isHidden():
                    item.setCheckState(0, Qt.CheckState.Checked)
        self.update_summary()

    def selected(self):
        return {key for key, item in self.rows.items()
                if not item.isHidden() and item.checkState(0) == Qt.CheckState.Checked}

    def update_summary(self):
        count = len(self.selected())
        self.summary.setText(f"共隐藏 {len(self.rows)} 路，当前勾选 {count} 路" if self.rows else "暂无隐藏通道")
        self.restore.setEnabled(bool(count))

    def submit(self):
        selected = self.selected()
        if selected and self.parentWidget()._restore_hidden(selected):
            self.accept()
