import json
import sys
from pathlib import Path


def load_app_info(path: Path | None = None) -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        from _quickreplay_build_info import TITLE, VERSION

        return TITLE, VERSION

    defaults = ("QuickReplay 快速回放", "1.4.4")
    if path is None:
        path = Path(__file__).resolve().parent.parent / "app_info.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    values = [data.get("title"), data.get("version")]
    return tuple(value.strip() if isinstance(value, str) and value.strip() else fallback
                 for value, fallback in zip(values, defaults))
