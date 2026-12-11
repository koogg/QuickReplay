import sys
from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QIcon


_ASSETS = (Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent) / "assets"


def icon_path(name: str) -> Path:
    return _ASSETS / "icons" / f"{name}.svg"


@lru_cache(maxsize=None)
def icon(name: str) -> QIcon:
    return QIcon(str(icon_path(name)))


@lru_cache(maxsize=1)
def app_icon() -> QIcon:
    return QIcon(str(_ASSETS / "quickreplay.ico"))
