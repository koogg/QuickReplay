import sys
from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import QAbstractButton, QApplication


_ASSETS = (Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent) / "assets"


def icon_path(name: str) -> Path:
    return _ASSETS / "icons" / f"{name}.svg"


_names = {}


@lru_cache(maxsize=None)
def _icon(name: str, tint: bool) -> QIcon:
    source = QIcon(str(icon_path(name)))
    if tint:
        result = QIcon()
        for side in (16, 20, 24, 32, 48):
            image = source.pixmap(side, side)
            if image.isNull():
                continue
            painter = QPainter(image)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            painter.fillRect(image.rect(), QColor("#334e68"))
            painter.end()
            result.addPixmap(image)
    else:
        result = source
    _names[result.cacheKey()] = name
    return result


def icon(name: str, *, accent=False) -> QIcon:
    app = QApplication.instance()
    return _icon(name, not accent and app is not None and app.property("theme") == "light")


def refresh_icons(app):
    for widget in app.allWidgets():
        if isinstance(widget, QAbstractButton):
            name = _names.get(widget.icon().cacheKey())
            if name:
                widget.setIcon(icon(name, accent=widget.property("accent")))
        for action in widget.actions():
            name = _names.get(action.icon().cacheKey())
            if name:
                action.setIcon(icon(name))


@lru_cache(maxsize=1)
def app_icon() -> QIcon:
    return QIcon(str(_ASSETS / "quickreplay.ico"))
