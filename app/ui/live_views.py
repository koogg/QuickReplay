from dataclasses import replace
from itertools import chain
from uuid import uuid4

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QInputDialog, QMenu, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
)

from app.config import WallChannel, WallLayout
from app.layouts import remap_positions
from app.ui.layout_editor import LayoutEditor
from app.ui.channel_picker import ChannelPicker

ROLE = Qt.ItemDataRole.UserRole


class ChannelTree(QTreeWidget):
    reordered = Signal(str, int, int)
    devices_dropped = Signal(tuple, str)

    def __init__(self):
        super().__init__()
        self.setObjectName("channelTree")
        self.setIndentation(12)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setDropIndicatorShown(True)
        self.drag_ref = None
        self.drag_group = ()
        self.drag_devices = ()

    @staticmethod
    def device_id(item):
        # A compact camera is a channel directly under the group.
        parent = item.parent() if item else None
        group = parent.data(0, ROLE) if parent else None
        meta = item.data(0, ROLE) if item else None
        if group and group[0] == "group" and meta and meta[0] in ("device", "channel"):
            return meta[1]

    def selected_devices(self):
        return tuple(key for row in self.selectedItems() if (key := self.device_id(row)))

    def startDrag(self, actions):
        item = self.currentItem()
        meta = item.data(0, ROLE) if item else None
        if not meta:
            return
        if self.device_id(item) and item.isSelected():
            self.drag_devices = self.selected_devices()
        if meta[0] in ("channel", "saved") and len(self.drag_devices) <= 1:
            self.drag_ref = WallChannel(*meta[1:4])
            self.drag_group = meta[4:] if meta[0] == "saved" else ()
        if not self.drag_devices and not self.drag_ref:
            return
        drag = QDrag(self)
        data = QMimeData()
        if self.drag_devices:
            data.setData("application/x-quickreplay-devices", b"1")
        if self.drag_ref:
            data.setData("application/x-quickreplay-channel", b"1")
        drag.setMimeData(data)
        try:
            drag.exec(Qt.DropAction.CopyAction)
        finally:
            self.drag_ref = None
            self.drag_group = self.drag_devices = ()
            drag.deleteLater()

    def dragEnterEvent(self, event):
        if event.source() is self and (self.drag_devices or self.drag_group):
            event.acceptProposedAction()

    def _drop_target(self, event):
        if event.source() is not self:
            return None
        target = self.itemAt(event.position().toPoint())
        meta = target.data(0, ROLE) if target else None
        if meta and self.drag_devices and meta[0] == "group":
            return meta
        if meta and self.drag_group and meta[0] == "saved" and meta[4] == self.drag_group[0]:
            return meta

    def dragMoveEvent(self, event):
        if self._drop_target(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        meta = self._drop_target(event)
        if not meta:
            event.ignore()
            return
        if meta[0] == "group":
            self.devices_dropped.emit(self.drag_devices, meta[1])
        else:
            self.reordered.emit(meta[4], self.drag_group[1], meta[5])
        event.acceptProposedAction()


class LiveViews:
    def __init__(self, window, toolbar):
        self.win = window
        self.cfg = window.config
        self.current = None
        self.personal = None
        self.dirty = False
        self.combo = QComboBox()
        self.combo.setMaximumWidth(170)
        self.combo.setToolTip("打开画面方案、收藏组或新建空白布局")
        self.combo.activated.connect(self.choose)
        toolbar.addWidget(self.combo)
        self.save_button = QPushButton("保存方案")
        self.save_button.clicked.connect(lambda: self.save())
        toolbar.addWidget(self.save_button)
        self.more = more = QPushButton("画面管理")
        self.menu = QMenu(more)
        self.menu.addAction("新建分屏模板…", lambda: self.design(blank=True))
        self.menu.addAction("另存当前分屏模板…", lambda: self.design())
        self.menu.addAction("分屏模板管理…", lambda: window._on_security_settings(section="layouts"))
        self.menu.addSeparator()
        self.menu.addAction("画面方案另存为…", lambda: self.save(copy=True))
        self.playback_action = self.menu.addAction("当前方案录像回放", lambda: self.playback(self.snapshot()))
        self.menu.addAction("画面方案管理…", lambda: window._on_security_settings(section="views"))
        self.menu.addAction("收藏组管理…", lambda: window._on_security_settings(section="favorites"))
        self.reset_personal = self.menu.addAction("清除我的画面，恢复默认登录方案…", self.clear_personal)
        more.setMenu(self.menu)
        toolbar.addWidget(more)
        self.refresh_combo()
        window.device_tree.reordered.connect(self.reorder)

    @property
    def grid(self):
        return self.win.video_grid

    def restore_personal(self):
        try:
            item = self.win.store.load_personal_view(self.win.access.viewer, self.cfg.devices)
        except (OSError, ValueError) as exc:
            self.win._append_log("WARN", f"无法读取个人画面，使用默认方案：{exc}")
            return
        if isinstance(item, WallLayout):
            self.personal = item
            self.refresh_combo()

    def clear_personal(self):
        if not self.win.access.restricted or not self.personal:
            return
        if QMessageBox.question(self.win, "清除我的画面", "清除本机保存的个人画面？下次登录将使用默认方案。",
                                defaultButton=QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        try:
            self.win.store.save_personal_view(self.win.access.viewer, None)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self.win, "清除失败", str(exc))
            return
        if self.current and self.current.id == self.personal.id:
            self.current = replace(self.current, id="", name="自定义画面")
        self.personal = None
        self.refresh_combo()
        self.set_access()

    def refresh_combo(self):
        self.combo.clear()
        self.combo.addItem("默认预览", "")
        if self.personal:
            self.combo.addItem("★ 我的画面", self.personal.id)
        self.combo.addItem("新建自定义画面", "new")
        for item in self.cfg.views:
            self.combo.addItem(item.name, item.id)
        self.combo.addItem("★ 全部收藏", "favorites")
        for item in self.cfg.favorites:
            self.combo.addItem(f"★ {item.name}", item.id)
        index = self.combo.findData(self.current.id or "new") if self.current else 0
        self.combo.setCurrentIndex(max(index, 0))
        title = "保存我的画面" if self.win.access.restricted else "保存方案"
        self.save_button.setText(title + (" *" if self.dirty else ""))

    def can_leave(self, *, defer_discard=False):
        if not self.dirty or not (self.win.can_manage or self.win.access.restricted):
            return True
        options = QMessageBox.StandardButton
        prompt = QMessageBox(QMessageBox.Icon.Question, "未保存的画面", "保存对当前画面方案的修改？",
                             options.Save | options.Discard | options.Cancel, self.win)
        for key, label in ((options.Save, "保存"), (options.Discard, "不保存"), (options.Cancel, "取消")):
            prompt.button(key).setText(label)
        prompt.setDefaultButton(options.Save)
        prompt.setEscapeButton(options.Cancel)
        choice = prompt.exec()
        prompt.deleteLater()
        if choice == options.Save:
            return self.save()
        if choice == options.Discard:
            if not defer_discard:
                self.dirty = False
            return True
        self.refresh_combo()
        return False

    def choose(self, index):
        key = self.combo.itemData(index)
        if not self.can_leave():
            return
        if not key:
            self.leave()
            self.win._connect_initial_recorder()
        elif self.personal and key == self.personal.id:
            self.open(self.personal)
        elif key == "new":
            self.open(WallLayout("", "自定义画面", "", (), 0 if self.grid.custom_layout else self.grid.grid_size,
                                 layout=self.grid.custom_layout))
        else:
            self.open(self.cfg.collection(key))

    def leave(self):
        if self.current is None:
            return
        self.win.patrol.stop()
        self.current = None
        self.dirty = False
        self.grid.stop_all()
        self.grid.set_grid_size(self.cfg.default_grid)
        self.win._restore_stream_mode()
        self.win._update_grid_choice()
        self.refresh_combo()

    def open(self, item, *, remember=True):
        if item is None or not self.can_leave():
            return
        win = self.win
        win.patrol.stop()
        win._active_device_id = None
        win._pending_location = None
        win._auto_preview = True
        self.current = item
        self.dirty = False
        win._switch_tab(0)
        self.grid.mute_preview(remember=True)
        scheme = item == self.personal or item in self.cfg.views
        self.grid.set_grid_size(item.layout or (item.page_size if scheme else item.grid_size or self.cfg.default_grid))
        win._update_grid_choice()
        win._restore_stream_mode()
        self.refresh_combo()
        self.connect(item)
        win._refresh_preview(reset_page=True)
        win._rebuild_device_tree()
        if scheme and not win.patrol.switching:
            if item.start_fullscreen and not win.isFullScreen():
                win._toggle_fullscreen()
            if item.rotation_seconds:
                win.patrol.start_pages()
        if remember and item in self.cfg.views and self.cfg.last_view != item.id:
            win._remember_preference(last_view=item.id)

    def connect(self, item):
        for key in dict.fromkeys(c.device_id for c in item.channels):
            dev = self.win._find_device(key)
            if dev and dev.enabled and not self.win.device_manager.is_requested(key):
                self.win.device_manager.connect_device(dev)

    def resolve(self, ref):
        if not ref:
            return ("", "", -1, -1, "")
        dev = self.win._find_device(ref.device_id)
        sess = self.win.device_manager.get_session(ref.device_id)
        ch = sess.channel(ref.channel_no)
        label = ch.name if dev and ch else ref.label
        online = dev and dev.enabled and sess.status == "online" and ch and ch.online
        return ref.device_id, dev.name if dev else "已移除", sess.user_id if online else -1, ref.channel_no, label

    def positions(self):
        if self.current:
            return list(self.current.positions)
        return [WallChannel(d, n, label) if n >= 0 and (d, n) not in self.grid._manual_stops else None
                for d, _, _, n, label in self.grid._playlist]

    def snapshot(self):
        return self.make_view(self.positions())

    def make_view(self, positions):
        old = self.current
        saved = old and (self.personal and old.id == self.personal.id or any(v.id == old.id for v in self.cfg.views))
        return WallLayout(old.id if saved else "", old.name if old else "自定义画面", "",
                          tuple(c for c in positions if c), 0 if self.grid.custom_layout else self.grid.grid_size,
                          old.stream_type if saved else -1,
                          rotation_seconds=old.rotation_seconds if saved else 0,
                          start_fullscreen=old.start_fullscreen if saved else False,
                          empty_slots=tuple(i for i, c in enumerate(positions) if not c), layout=self.grid.custom_layout)

    def design(self, *, blank=False):
        if not self.win._require_manage_password():
            return
        source = None if blank else self.grid.geometry_spec
        editor = LayoutEditor(self.win, self.cfg.layouts, source, copy=bool(source and source.id))
        ok = editor.exec()
        spec = editor.result_spec
        editor.deleteLater()
        if not ok or not spec:
            return
        if not self.win._commit_settings(layouts=[*self.cfg.layouts, spec]):
            return
        if self.current:
            positions = self.positions()
            if source:
                positions = remap_positions(source, spec, positions)
            self.grid.set_grid_size(spec)
            self.current = self.make_view(positions)
            self.dirty = True
            self.refresh_combo()
            self.win._refresh_preview(reset_page=True)
            self.win._update_grid_choice()
        else:
            self.win._on_grid_changed(spec)

    def save(self, copy=False):
        from app.ui.view_dialog import ViewEditor
        draft = self.snapshot()
        private = self.win.access.restricted
        if not private and not draft.channels:
            QMessageBox.information(self.win, "保存画面方案", "请先双击空位添加通道。")
            return False
        if private:
            draft = replace(draft, id=self.personal.id if self.personal else uuid4().hex, name="我的画面")
            editor = ViewEditor(self.cfg, self.win.device_manager, draft, self.win, personal=True)
        elif not self.win._require_manage_password():
            return False
        elif copy or not draft.id:
            editor = ViewEditor(self.cfg, self.win.device_manager, None, self.win, template=replace(draft, id="draft"))
            editor.name.setText(draft.name + (" 副本" if copy else ""))
        else:
            editor = ViewEditor(self.cfg, self.win.device_manager, draft, self.win)
        ok = editor.exec()
        item = editor.result_layout
        editor.deleteLater()
        if not ok or item is None:
            return False
        if private:
            try:
                self.win.store.save_personal_view(self.win.access.viewer, item)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self.win, "保存我的画面失败", str(exc))
                return False
            self.personal = item
            self.dirty = False
            self.set_access()
            self.open(item, remember=False)
            self.win.statusBar().showMessage("已保存我的画面，下次登录自动打开", 4000)
            return True
        views = [item if v.id == item.id else v for v in self.cfg.views]
        if item not in views:
            views.append(item)
        if not self.win._commit_settings(views=views, last_view=item.id):
            return False
        self.dirty = False
        self.current = item
        self.win._active_device_id = None
        self.win._auto_preview = True
        self.connect(item)
        if (item.layout or item.page_size) != self.grid.grid_choice:
            self.grid.set_grid_size(item.layout or item.page_size)
        self.win._restore_stream_mode()
        self.win._update_grid_choice()
        self.refresh_combo()
        self.win._refresh_preview()
        self.win._rebuild_device_tree()
        return True

    def edit(self, index, action, value=None):
        if action == "swap" and value == index:
            return
        positions = self.positions()
        offset = self.grid.current_page * self.grid.grid_size
        target = offset + index
        positions.extend([None] * max(0, target + 1 - len(positions)))
        if action == "favorite":
            if positions[target]:
                self.add_favorite(positions[target], value)
            return
        if action == "pick":
            dialog = ChannelPicker(self.cfg.devices, self.win.device_manager, self.win)
            ok = dialog.exec()
            chosen = dialog.selected()
            dialog.deleteLater()
            if not ok or not chosen:
                return
            value = chosen[0]
        if action == "swap":
            source = offset + value
            positions.extend([None] * max(0, source + 1 - len(positions)))
            positions[target], positions[source] = positions[source], positions[target]
        else:
            if value and any(c and (c.device_id, c.channel_no) == (value.device_id, value.channel_no)
                             for i, c in enumerate(positions) if i != target):
                QMessageBox.information(self.win, "添加通道", "该通道已经在画面中，请拖动交换位置。")
                return
            positions[target] = value
        self.current = self.make_view(positions)
        self.dirty = True
        self.win._active_device_id = None
        self.win._auto_preview = True
        self.refresh_combo()
        self.connect(self.current)
        self.grid._manual_stops.clear()
        self.win._refresh_preview()

    def set_access(self):
        private = self.win.access.restricted and self.personal is not None
        self.save_button.setVisible(self.win.can_manage or self.win.access.restricted)
        self.more.setVisible(self.win.can_play or private)
        self.more.setText("画面管理" if self.win.can_manage else "画面选项")
        for action in self.menu.actions():
            if action is self.reset_personal:
                action.setVisible(private)
            else:
                action.setVisible(self.win.can_manage or (action is self.playback_action and self.win.can_play))

    def playback(self, item):
        if not self.win.can_play:
            return
        if not item or not item.channels:
            return
        win = self.win
        enabled = {d.id for d in self.cfg.devices if d.enabled}
        refs = tuple((c.device_id, c.channel_no) for c in item.channels if c.device_id in enabled)
        if not refs:
            QMessageBox.information(win, "录像回放", "所选通道的录像机均已禁用。")
            return
        self.connect(item)
        win._switch_tab(1, camera=(refs[0][0], None))
        if len(refs) > win.playback_panel.MAX_CHANNELS:
            win.playback_panel.choose_channels(candidates=refs)
        else:
            win.playback_panel.select_cameras(refs)

    def build_tree(self, tree, expanded, current):
        self.favorite_nodes = {}
        root = QTreeWidgetItem(tree, ["★ 全部收藏", str(len(self.cfg.collection("favorites").channels))])
        root.setData(0, ROLE, ("favorite", "favorites"))
        root.setExpanded(expanded.get(root.text(0), True))
        selected = root if current == ("favorite", "favorites") else None
        for group in self.cfg.favorites:
            node = QTreeWidgetItem(root, [group.name, str(len(group.channels))])
            node.setData(0, ROLE, ("favorite", group.id))
            node.setExpanded(expanded.get(("favorite", group.id), False))
            if current == ("favorite", group.id):
                selected = node
            for i, ref in enumerate(group.channels):
                dev, name, user, number, label = self.resolve(ref)
                child = QTreeWidgetItem(node, [label, "在线" if user >= 0 else "离线"])
                self.favorite_nodes.setdefault(dev, []).append((ref, child))
                child.setToolTip(0, f"{name} · {label}")
                child.setData(0, ROLE, ("saved", dev, number, label, group.id, i))
                if current and current[0] == "saved" and current[1:3] == (dev, number) and current[4] == group.id:
                    selected = child
        return selected

    def refresh_favorites(self, device_id):
        for ref, child in self.favorite_nodes.get(device_id, ()):
            dev, name, user, number, label = self.resolve(ref)
            child.setText(0, label)
            child.setText(1, "在线" if user >= 0 else "离线")
            child.setToolTip(0, f"{name} · {label}")
            meta = child.data(0, ROLE)
            child.setData(0, ROLE, ("saved", dev, number, label, *meta[4:]))

    def favorite_menu(self, menu, ref):
        if not self.win.can_manage:
            return
        sub = menu.addMenu("添加到收藏组")
        for group in self.cfg.favorites:
            action = sub.addAction(group.name)
            action.setEnabled(not any((c.device_id, c.channel_no) == (ref.device_id, ref.channel_no) for c in group.channels))
            action.triggered.connect(lambda _, key=group.id: self.add_favorite(ref, key))
        sub.addAction("新建收藏组…", lambda: self.add_favorite(ref, None))

    def tree_menu(self, menu, meta):
        if not self.win.can_manage:
            if meta[0] == "favorite":
                item = self.cfg.collection(meta[1])
                menu.addAction("打开全部通道", lambda: self.open(item))
            else:
                ref = WallChannel(*meta[1:4])
                self.navigation_menu(menu, ref)
                item = WallLayout("", "", "", (ref,))
            if self.win.can_play:
                menu.addAction("录像回放", lambda: self.playback(item))
            return
        if meta[0] == "favorite":
            group = self.cfg.collection(meta[1])
            menu.addAction("打开全部通道", lambda: self.open(group))
            menu.addAction("录像回放", lambda: self.playback(group))
            if group and group in self.cfg.favorites:
                index = self.cfg.favorites.index(group)
                for delta, title in ((-1, "上移收藏组"), (1, "下移收藏组")):
                    action = menu.addAction(title, lambda checked=False, step=delta: self.move_group(group.id, step))
                    action.setEnabled(0 <= index + delta < len(self.cfg.favorites))
        else:
            ref = WallChannel(*meta[1:4])
            self.navigation_menu(menu, ref)
            menu.addAction("录像回放", lambda: self.playback(WallLayout("", "", "", (ref,))))
            self.favorite_menu(menu, ref)
            menu.addAction("移出收藏组", lambda: self.reorder(meta[4], meta[5], None))
        menu.addAction("新建收藏组…", lambda: self.add_favorite(None, None))
        menu.addAction("管理收藏组…", lambda: self.win._on_security_settings(section="favorites"))

    def navigation_menu(self, menu, ref):
        for title, action in (("定位到画面", "locate"), ("单画面查看", "zoom"),
                              ("在当前窗口播放", "current"), ("在空闲窗口播放", "empty")):
            menu.addAction(title, lambda checked=False, op=action: self.navigate(ref, op))
        menu.addSeparator()

    def _confirm_page(self, label, page):
        if self.cfg.locate_auto_page or page == self.grid.current_page:
            return True
        return QMessageBox.question(self.win, "定位通道", f"“{label}”位于第 {page+1} 页，是否跳转？",
                                    defaultButton=QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def locate(self, ref, zoom, playlist, *, confirm=True):
        key = (ref.device_id, ref.channel_no)
        index = next((i for i, item in enumerate(playlist) if (item[0], item[3]) == key), None)
        if index is None:
            return False
        item = playlist[index]
        page, slot = divmod(index, self.grid.grid_size)
        if confirm and page != self.grid.current_page and not self.cfg.locate_auto_page:
            if not self._confirm_page(item[4], page):
                if not self.grid._playlist:
                    self.grid.set_playlist_and_play(self.win._build_playlist(), reset_page=False)
                return True
            playlist = self.win._build_playlist()
            if index >= len(playlist) or (playlist[index][0], playlist[index][3]) != key:
                return False
            item = playlist[index]
        self.grid.play_channel_smart(*item, items=playlist, zoom=zoom)
        status = "已定位" if item[2] >= 0 else "已定位 · 设备未连接或通道离线"
        self.win.statusBar().showMessage(
            f"{status} · {item[1]} · {item[4]} · 第 {page+1}/{self.grid.total_pages()} 页 · 窗口 {slot+1}",
            max(3000, self.cfg.highlight_seconds * 1000))
        return True

    def _placement(self, ref, empty):
        box = QMessageBox(self.win)
        box.setWindowTitle("选择播放位置")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f"当前方案中没有“{ref.label}”。请选择播放位置，原方案只在保存后更新。")
        actions = {}
        if empty is not None:
            actions[box.addButton("使用空位", QMessageBox.ButtonRole.AcceptRole)] = "empty"
        for label, action in (("临时替换当前窗口", "current"), ("添加到新的一页", "page"),
                              ("切换到录像机预览", "device")):
            actions[box.addButton(label, QMessageBox.ButtonRole.ActionRole)] = action
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        result = actions.get(box.clickedButton())
        box.deleteLater()
        return result

    def navigate(self, ref, action=None):
        win, grid = self.win, self.grid
        dev = win._find_device(ref.device_id)
        if not dev:
            return
        if win.workspace_stack.currentIndex() != 0:
            win._switch_tab(0)
        action = action or self.cfg.channel_double_click
        zoom = action == "zoom"
        # Use the active page model, including channel order, offline rows and reserved positions.
        if action in ("locate", "zoom") and win._auto_preview and self.locate(ref, zoom, grid._playlist):
            return
        if action in ("locate", "zoom") and not self.current:
            if not dev.enabled:
                win.statusBar().showMessage("录像机已停用", 3000)
                return
            if win._active_device_id != dev.id or win.device_manager.get_session(dev.id).status != "online":
                win._activate_device(dev, location=(ref, zoom))
                return
            win._auto_preview = True
            win._pending_location = None
            if not self.locate(ref, zoom, win._build_playlist()):
                win.statusBar().showMessage(f"未找到通道 · {ref.label}", 3000)
            return

        positions = self.positions()
        key = (ref.device_id, ref.channel_no)
        existing = next((i for i, c in enumerate(positions) if c and (c.device_id, c.channel_no) == key), None)
        size = grid.grid_size
        offset = grid.current_page * size
        selected = offset + grid.selected_slot
        placing = existing is None or (action == "current" and existing != selected)
        if placing:
            capacity = max(size, ((len(positions)+size-1)//size)*size)
            free = next((i for i in chain((selected,), range(offset, capacity), range(offset))
                         if i >= len(positions) or positions[i] is None), None)
            if action in ("locate", "zoom"):
                action = self.cfg.missing_channel
                if action == "ask" or (action == "empty" and free is None):
                    action = self._placement(ref, free)
                    if not action:
                        return
            if action == "device":
                win._activate_device(dev, location=(ref, zoom))
                return
            if action == "empty" and free is None:
                win.statusBar().showMessage("没有空闲窗口，可右键选择在当前窗口播放。", 4000)
                return
            target = {"current": selected, "empty": free, "page": capacity}[action]
            if action != "page" and not self._confirm_page(ref.label, target // size):
                return
            positions.extend([None] * max(0, target+1-len(positions)))
            if existing is not None:
                positions[existing] = positions[target]
            positions[target] = ref
            self.current = self.make_view(positions)
            self.dirty = True
            win._active_device_id = None
            self.refresh_combo()
        win._pending_location = None
        win._auto_preview = True
        if dev.enabled and not win.device_manager.is_requested(dev.id):
            win.device_manager.connect_device(dev)
        self.locate(ref, zoom, win._build_playlist(), confirm=not placing)

    def add_favorite(self, ref, key):
        if not self.win._require_manage_password():
            return
        groups = list(self.cfg.favorites)
        if not key:
            name, ok = QInputDialog.getText(self.win, "新建收藏组", "收藏组名称")
            if not ok or not name.strip():
                return
            if any(g.name.casefold() == name.strip().casefold() for g in groups):
                QMessageBox.warning(self.win, "新建收藏组", "收藏组名称重复。")
                return
            groups.append(WallLayout(uuid4().hex, name.strip(), "", (ref,) if ref else ()))
        else:
            for i, group in enumerate(groups):
                if group.id == key:
                    if any((c.device_id, c.channel_no) == (ref.device_id, ref.channel_no) for c in group.channels):
                        return
                    groups[i] = replace(group, channels=(*group.channels, ref))
                    break
        self.commit_groups(groups)

    def move_group(self, key, delta):
        groups = list(self.cfg.favorites)
        i = next((i for i, g in enumerate(groups) if g.id == key), -1)
        if i >= 0 and 0 <= i + delta < len(groups) and self.win._require_manage_password():
            groups.insert(i + delta, groups.pop(i))
            self.commit_groups(groups)

    def reorder(self, key, source, target):
        group = self.cfg.collection(key)
        if not group or not self.win._require_manage_password():
            return
        channels = list(group.channels)
        ref = channels.pop(source)
        if target is not None:
            channels.insert(target, ref)
        changed = replace(group, channels=tuple(channels))
        self.commit_groups([changed if v.id == key else v for v in self.cfg.favorites])

    def commit_groups(self, groups):
        if self.win._commit_settings(favorites=groups):
            self.reload()

    def reload(self):
        if self.current and self.current.id and not self.dirty:
            item = self.cfg.collection(self.current.id)
            if not item:
                self.leave()
            elif item != self.current:
                self.open(item, remember=False)
        self.refresh_combo()
        self.win._rebuild_device_tree()
