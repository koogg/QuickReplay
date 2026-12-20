"""Layout editing uses one painted widget and never opens decoder windows."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QIODevice, QRectF, QSaveFile, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QMenu, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from app.config import GRID_SIZES
from app.layouts import Layout, SIDES, points


def grid_choices(box, layouts, current, *, automatic=False):
    blocked = box.blockSignals(True)
    box.clear()
    if automatic:
        box.addItem("自动选择分屏", 0)
    for size in GRID_SIZES:
        box.addItem(f"{size} 画面", size)
    for item in layouts:
        box.addItem(f"{item.name} · {len(item.cells)} 画面", item)
    if isinstance(current, Layout) and current not in layouts:
        box.addItem(f"{current.name} · 模板布局", current)
    box.setCurrentIndex(next((i for i in range(box.count()) if box.itemData(i) == current), 0))
    box.blockSignals(blocked)
    box.setToolTip(box.currentText())


class GridCanvas(QWidget):
    selected = Signal()
    command = Signal(str)

    def __init__(self, spec, editable=True):
        super().__init__()
        self.spec = spec
        self.editable = editable
        self.origin = self.selection = None
        self.setMinimumSize(440 if editable else 240, 260 if editable else 150)
        if editable:
            self.setCursor(Qt.CursorShape.CrossCursor)

    def coordinate(self, event):
        n = self.spec.side
        pos = event.position()
        return (max(0, min(n-1, int(pos.y()*n/self.height()))),
                max(0, min(n-1, int(pos.x()*n/self.width()))))

    def select_to(self, end):
        y, x = self.origin
        r, c = end
        if self.origin == end:
            self.selection = next(cell for cell in self.spec.cells if end in points(cell))
        else:
            self.selection = (min(y, r), min(x, c), abs(y-r)+1, abs(x-c)+1)
        self.update()
        self.selected.emit()

    def mousePressEvent(self, event):
        if not self.editable:
            return
        pos = self.coordinate(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = pos
            self.select_to(pos)
        elif event.button() == Qt.MouseButton.RightButton:
            if not self.selection or pos not in points(self.selection):
                self.origin = pos
                self.select_to(pos)
            self.origin = None
            menu = QMenu(self)
            for text, action in COMMANDS:
                menu.addAction(text, lambda checked=False, key=action: self.command.emit(key))
            menu.exec(event.globalPosition().toPoint())
            menu.deleteLater()

    def mouseMoveEvent(self, event):
        if self.origin is not None:
            self.select_to(self.coordinate(event))

    def mouseReleaseEvent(self, event):
        if self.origin is not None:
            self.select_to(self.coordinate(event))
            self.origin = None

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0b111b"))
        if not self.spec:
            painter.end()
            return
        dx, dy = self.width()/self.spec.side, self.height()/self.spec.side

        def rect(cell):
            r, c, h, w = cell
            return QRectF(c*dx, r*dy, w*dx, h*dy).adjusted(2, 2, -2, -2)

        for i, cell in enumerate(self.spec.cells):
            box = rect(cell)
            focus = i in self.spec.focus
            merged = cell[2:] != (1, 1)
            painter.fillRect(box, QColor("#383325" if focus else "#193557" if merged else "#182435"))
            painter.setPen(QColor("#ffc45a" if focus else "#78b7fa" if merged else "#405875"))
            painter.drawRect(box)
            painter.setPen(QColor("#ffda91" if focus else "#e1ebfa"))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, ("★ " if focus else "") + str(i+1))
        if self.selection:
            box = rect(self.selection)
            painter.fillRect(box, QColor(35, 133, 255, 70))
            painter.setPen(QPen(QColor("#61b9ff"), 2))
            painter.drawRect(box)
        painter.end()


COMMANDS = (("合并窗口", "merge"), ("拆分窗口", "split"), ("切换重点 ★", "focus"))


class LayoutEditor(QDialog):
    def __init__(self, parent, layouts, source=None, *, copy=False):
        super().__init__(parent)
        self.setWindowTitle("自定义布局")
        self.resize(770, 570)
        self.layouts = layouts
        self.key = source.id if source and not copy and source.id else uuid4().hex
        self.result_spec = None
        self.history, self.future = [], []
        source = source or Layout.standard(9)
        root = QVBoxLayout(self)
        header = QHBoxLayout()
        root.addLayout(header)
        header.addWidget(QLabel("布局名称"))
        self.name = QLineEdit(source.name + (" 副本" if source.name and copy else ""))
        self.name.setPlaceholderText("例如 车间双重点")
        self.name.setMaxLength(60)
        header.addWidget(self.name, 1)
        self.side = QComboBox()
        for n in SIDES:
            self.side.addItem(f"{n} × {n}  底图", n)
        self.side.setCurrentIndex(self.side.findData(source.side))
        self.side.activated.connect(lambda _: self.reset())
        header.addWidget(self.side)
        tools = QHBoxLayout()
        root.addLayout(tools)
        self.buttons = {}
        for text, key in (*COMMANDS, ("撤销", "undo"), ("重做", "redo"), ("重置", "reset")):
            button = QPushButton(text)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, op=key: self.apply(op))
            self.buttons[key] = button
            tools.addWidget(button)
        QShortcut(QKeySequence.StandardKey.Undo, self, activated=lambda: self.apply("undo"))
        QShortcut(QKeySequence.StandardKey.Redo, self, activated=lambda: self.apply("redo"))
        self.canvas = GridCanvas(source)
        self.canvas.command.connect(self.apply)
        self.canvas.selected.connect(self.refresh)
        root.addWidget(self.canvas, 1)
        self.tip = QLabel()
        self.tip.setWordWrap(True)
        root.addWidget(self.tip)
        bottom = QHBoxLayout()
        root.addLayout(bottom)
        bottom.addStretch()
        save = QPushButton("保存布局")
        save.setProperty("accent", True)
        save.clicked.connect(self.save)
        bottom.addWidget(save)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        bottom.addWidget(cancel)
        self.refresh()

    def refresh(self):
        spec = self.canvas.spec
        self.side.setCurrentIndex(self.side.findData(spec.side))
        self.buttons["undo"].setEnabled(bool(self.history))
        self.buttons["redo"].setEnabled(bool(self.future))
        for _, key in COMMANDS:
            self.buttons[key].setEnabled(bool(self.canvas.selection))
        self.tip.setText(f"{len(spec.cells)} 个窗口 · 拖动框选后合并，单击选中整个窗口。★ 优先高清。布局只保存排列。")
        self.canvas.update()

    def reset(self):
        self.replace_spec(Layout.standard(self.side.currentData() ** 2))

    def replace_spec(self, spec):
        if spec != self.canvas.spec:
            self.history.append(self.canvas.spec)
            self.future.clear()
            self.canvas.spec = spec
        self.canvas.selection = None
        self.refresh()

    def apply(self, op):
        if op == "reset":
            self.reset()
        elif op in ("undo", "redo"):
            src, dest = (self.history, self.future) if op == "undo" else (self.future, self.history)
            if src:
                dest.append(self.canvas.spec)
                self.canvas.spec = src.pop()
                self.canvas.selection = None
                self.refresh()
        elif self.canvas.selection:
            try:
                self.replace_spec(self.canvas.spec.change(self.canvas.selection, op))
            except ValueError as exc:
                self.tip.setText(str(exc))

    def save(self):
        name = self.name.text().strip()
        if not name or any(v.id != self.key and v.name.casefold() == name.casefold() for v in self.layouts):
            self.tip.setText("请填写未使用的布局名称。")
            self.name.setFocus()
            return
        self.result_spec = replace(self.canvas.spec, id=self.key, name=name)
        self.accept()


class LayoutPage(QWidget):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog
        self.items = list(dialog.config.layouts)
        root = QVBoxLayout(self)
        tools = QHBoxLayout()
        root.addLayout(tools)
        for title, key in (("新建", "new"), ("编辑 / 重命名", "edit"), ("复制", "copy"),
                           ("删除", "delete"), ("导入布局", "import"), ("导出布局", "export")):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, op=key: self.action(op))
            tools.addWidget(button)
        body = QHBoxLayout()
        root.addLayout(body, 1)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda *_: self.action("edit"))
        self.list.currentRowChanged.connect(self.preview)
        body.addWidget(self.list, 2)
        self.canvas = GridCanvas(None, False)
        body.addWidget(self.canvas, 3)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setMaximumHeight(60)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.status)
        root.addWidget(QLabel("布局不含设备与通道。修改后请点击画面管理下方的“保存”。"))
        self.refresh()

    def current(self):
        i = self.list.currentRow()
        return self.items[i] if 0 <= i < len(self.items) else None

    def references(self, spec):
        d = self.dialog
        refs = ["默认分屏"] if d.grid_choice.currentData() == spec else []
        for kind, rows in (("方案", d._collections["views"]), ("大屏", d._wall_layouts)):
            refs.extend(f"{kind} · {row.name}" for row in rows if row.layout == spec)
        return refs

    def preview(self):
        item = self.current()
        self.canvas.spec = item
        self.canvas.update()
        if item:
            refs = self.references(item)
            self.status.setText(f"{item.side} × {item.side} 底图 · {len(item.cells)} 窗口 · " +
                                ("、".join(refs) if refs else "未被引用"))
            self.status.setToolTip("\n".join(refs))
        else:
            self.status.setToolTip("")
            self.status.setText("点击“新建”设计布局，也可导入 .qrlayout 文件。")

    def refresh(self, index=0):
        self.list.clear()
        self.list.addItems([item.name for item in self.items])
        self.list.setCurrentRow(min(index, len(self.items)-1))
        self.preview()

    def action(self, op):
        item = self.current()
        if op not in ("new", "import") and not item:
            return
        if op == "export":
            name, _ = QFileDialog.getSaveFileName(self, "导出布局", "布局.qrlayout", "布局 (*.qrlayout)")
            if name:
                file = QSaveFile(name)
                data = item.export_bytes()
                if not file.open(QIODevice.OpenModeFlag.WriteOnly) or file.write(data) != len(data) or not file.commit():
                    QMessageBox.warning(self, "导出失败", file.errorString())
            return
        d = self.dialog
        default = d.grid_choice.currentData()
        index = self.list.currentRow()
        if op == "delete":
            refs = self.references(item)
            if refs:
                QMessageBox.information(self, "布局正在使用", "请先更换以下引用的布局：\n" + "\n".join(refs))
                return
            if QMessageBox.question(self, "删除布局", f"确定删除“{item.name}”？") != QMessageBox.StandardButton.Yes:
                return
            self.items.pop(index)
        else:
            source = item if op in ("edit", "copy") else None
            if op == "import":
                name, _ = QFileDialog.getOpenFileName(self, "导入布局", "", "布局 (*.qrlayout)")
                if not name:
                    return
                try:
                    source = Layout.read(Path(name))
                except (ValueError, OSError) as exc:
                    QMessageBox.warning(self, "导入失败", str(exc))
                    return
            editor = LayoutEditor(self, self.items, source, copy=op == "copy")
            ok = editor.exec()
            updated = editor.result_spec
            editor.deleteLater()
            if not ok or not updated:
                return
            if op == "edit":
                refs = self.references(item)
                if refs and updated != item:
                    impact = [f"格位数 {len(item.cells)} → {len(updated.cells)}"]
                    if default == item:
                        impact.append("普通预览默认分屏")
                    for label, rows in (("方案", d._collections["views"]), ("大屏", d._wall_layouts)):
                        for row in rows:
                            if row.layout == item:
                                changed = row.with_layout(updated)
                                line = f"{label}「{row.name}」 {row.page_count} 页 → {changed.page_count} 页"
                                if label == "大屏" and changed.page_count > 1 and not row.rotation_seconds:
                                    line += "（未开启轮巡，后续页需手动切换）"
                                impact.append(line)
                    buttons = QMessageBox.StandardButton
                    answer = QMessageBox.question(self, "更新共享布局", "\n".join(impact) +
                        "\n合并时保留左上角通道，其余通道移至后续页。\n是：更新全部引用　否：另存为新模板",
                        buttons.Yes | buttons.No | buttons.Cancel, buttons.Cancel)
                    if answer == buttons.No:
                        names = {spec.name.casefold() for spec in self.items}
                        name = updated.name
                        suffix = 1
                        while name.casefold() in names:
                            name = f"{updated.name[:24]} 副本{suffix}"
                            suffix += 1
                        self.items.append(replace(updated, id=uuid4().hex, name=name))
                        grid_choices(d.grid_choice, self.items, default)
                        self.refresh(len(self.items) - 1)
                        return
                    if answer != buttons.Yes:
                        return
                self.items[index] = updated
                if default == item:
                    default = updated
                for rows in (d._collections["views"], d._wall_layouts):
                    rows[:] = [row.with_layout(updated) if row.layout == item else row for row in rows]
                d._refresh_collections(d.startup_choice.currentData())
            else:
                index = len(self.items)
                self.items.append(updated)
        grid_choices(d.grid_choice, self.items, default)
        self.refresh(index)
