"""Local navigation preferences. No device names, endpoints or credentials on disk."""
from hashlib import sha256
from pathlib import Path

from PySide6.QtCore import QSettings, QTimer, Qt


def key(item):
    meta = item.data(0, Qt.ItemDataRole.UserRole)
    if not meta:
        return ""
    identity = tuple(meta[:3])
    if meta[0] == "saved":
        identity += (meta[4],)
    return sha256(repr(identity).encode()).hexdigest()


class TreeState:
    def __init__(self, tree, store, config):
        self.tree = tree
        self.config = config
        directory = getattr(store, "data_dir", None)
        self.settings = QSettings(str(directory / "tree.ini"), QSettings.Format.IniFormat) if isinstance(directory, Path) else None
        self.timer = QTimer(tree)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.flush)
        self.expanded = {}
        self.selected = ""
        self.reset()
        tree.itemExpanded.connect(self.changed)
        tree.itemCollapsed.connect(self.changed)
        tree.currentItemChanged.connect(self.select)

    def reset(self):
        self.expanded.clear()
        if self.settings and self.config.tree_mode == "remember":
            for name in self.settings.allKeys():
                if name.startswith("open/"):
                    self.expanded[name[5:]] = self.settings.value(name) == "1"
        self.selected = (self.settings.value("selected", "") if self.settings and self.config.remember_selection else "")

    def changed(self, item):
        self.expanded[key(item)] = item.isExpanded()
        self.timer.start(800)

    def select(self, item, previous=None):
        if item:
            self.selected = key(item)
            self.timer.start(800)

    def flush(self):
        self.timer.stop()
        if self.settings:
            if self.config.tree_mode == "remember":
                for name, value in self.expanded.items():
                    self.settings.setValue("open/" + name, "1" if value else "0")
            self.settings.setValue("selected", self.selected if self.config.remember_selection else "")
            self.settings.sync()

    def restore(self, current):
        branches = []

        def visit(item, root=False):
            nonlocal current
            if current is None and self.selected and key(item) == self.selected:
                current = item
            kind = item.data(0, Qt.ItemDataRole.UserRole)[0]
            if item.childCount() or kind in ("device", "group", "favorite"):
                default = self.config.tree_mode == "expand"
                if self.config.tree_mode == "remember":
                    default = self.config.expand_new_groups if root else (
                        kind == "device" and self.config.expand_new_recorders)
                branches.append((item, self.expanded.get(key(item), default)))
                for i in range(item.childCount()):
                    visit(item.child(i))
        for i in range(self.tree.topLevelItemCount()):
            visit(self.tree.topLevelItem(i), True)
        if current is not None:
            self.tree.setCurrentItem(current)
        # setCurrentItem may expand ancestors. Preserve explicitly collapsed parents.
        for item, expanded in branches:
            item.setExpanded(expanded)
