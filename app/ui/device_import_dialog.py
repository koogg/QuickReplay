from pathlib import Path

from PySide6.QtCore import QIODevice, QSaveFile, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from app.device_import import ImportFormatError, read_devices, template_bytes


class DeviceImportDialog(QDialog):
    def __init__(self, existing, group, parent=None):
        super().__init__(parent)
        self.existing = existing
        self.group = group
        self.devices = []
        self.path = None
        self.setWindowTitle("批量导入设备")
        self.resize(880, 540)
        layout = QVBoxLayout(self)
        note = QLabel("首行须含品牌和 IP 或域名，支持中英文表头及调整列顺序。"
                      "仅导入设备，忽略通道号、通道名称和 RTSP 端口。"
                      f"分组留空时归入「{group}」，新分组会自动创建。")
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setWordWrap(True)
        layout.addWidget(note)
        tools = QHBoxLayout()
        layout.addLayout(tools)
        for title, callback in (("下载 Excel 模板", self.save_template), ("选择导入文件…", self.choose_file)):
            button = QPushButton(title)
            button.clicked.connect(callback)
            tools.addWidget(button)
        self.filename = QLabel("支持 Excel (.xlsx) 和 CSV，最多 1000 行")
        self.filename.setTextFormat(Qt.TextFormat.PlainText)
        tools.addWidget(self.filename, 1)
        options = QHBoxLayout()
        layout.addLayout(options)
        options.addWidget(QLabel("统一密码"))
        self.password = QLineEdit()
        self.password.setPlaceholderText("可选，仅用于表格中密码留空的设备")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.textChanged.connect(self.invalidate)
        options.addWidget(self.password, 1)
        self.recheck = QPushButton("重新校验")
        self.recheck.clicked.connect(self.preview)
        self.recheck.setEnabled(False)
        options.addWidget(self.recheck)
        layout.addWidget(QLabel("表格中的密码和密钥为明文，请妥善保管。导入只新增设备，不会覆盖记录或立即连接。"))
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["行号", "设备名称", "品牌", "地址 / 服务端口", "分组", "校验结果"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        for i, width in enumerate((55, 140, 80, 180, 115)):
            self.table.setColumnWidth(i, width)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)
        footer = QHBoxLayout()
        layout.addLayout(footer)
        self.summary = QLabel("选择文件后自动校验，确认后再保存。")
        self.summary.setWordWrap(True)
        footer.addWidget(self.summary, 1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        self.confirm = QPushButton("确认导入")
        self.confirm.setProperty("accent", True)
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self.accept)
        footer.addWidget(self.confirm)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

    def save_template(self):
        path, _ = QFileDialog.getSaveFileName(self, "保存设备导入模板", "QuickReplay-Devices.xlsx", "Excel 工作簿 (*.xlsx)")
        if not path:
            return
        try:
            data = template_bytes()
            output = QSaveFile(path)
            if (not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data)
                    or not output.commit()):
                raise OSError
        except Exception:
            QMessageBox.warning(self, "保存失败", "无法生成模板，请检查 Excel 组件、文件占用和目录权限。")
            return
        QMessageBox.information(self, "模板已保存", "请填写「设备清单」并保存，然后选择导入文件。")

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择设备清单", "", "设备清单 (*.xlsx *.csv)")
        if path:
            self.path = Path(path)
            self.filename.setText(self.path.name)
            self.recheck.setEnabled(True)
            self.preview()

    def invalidate(self):
        self.devices = []
        self.confirm.setEnabled(False)
        self.table.setRowCount(0)
        if self.path:
            self.summary.setText("请重新校验后再导入。")

    def preview(self):
        self.invalidate()
        try:
            rows = read_devices(self.path, self.existing, self.group, self.password.text())
        except OSError:
            self.summary.setText("文件读取失败，请检查文件路径和访问权限。")
            return
        except ImportError:
            self.summary.setText("缺少 Excel 组件，请安装 openpyxl 和 defusedxml，或使用 CSV。")
            return
        except ImportFormatError as exc:
            self.summary.setText(str(exc))
            return
        except Exception:
            # Never echo parser exceptions that could contain source values.
            self.summary.setText("文件格式异常，请使用完整的 Excel 模板或 UTF-8 / GB18030 编码的 CSV。")
            return
        self.table.setRowCount(len(rows))
        errors = duplicates = 0
        for index, row in enumerate(rows):
            dev = row.device
            if row.error:
                errors += 1
                values = ("", "", "", "", "错误 · " + row.error)
            else:
                if row.duplicate:
                    duplicates += 1
                else:
                    self.devices.append(dev)
                values = (dev.name, "海康威视" if dev.vendor == "hikvision" else "大华",
                          f"{dev.host} / {dev.port}", dev.group, "跳过 · " + row.duplicate if row.duplicate else "可导入")
            for col, value in enumerate((str(row.number), *values)):
                cell = QTableWidgetItem(value)
                if col == 5:
                    cell.setToolTip(value)
                self.table.setItem(index, col, cell)
        self.table.resizeRowsToContents()
        count = len(self.devices)
        self.summary.setText(f"可新增 {count} 台，跳过重复 {duplicates} 台，错误 {errors} 行。"
                             + (" 请修正文件后重新校验。" if errors else ""))
        if errors:
            self.devices.clear()
        self.confirm.setEnabled(bool(self.devices))
