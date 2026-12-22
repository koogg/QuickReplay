import json
import re
import sys
from pathlib import Path


def release_info(path: Path) -> tuple[str, str, tuple[int, ...]]:
    """Strict metadata for the package name, frozen app and Windows resource."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("title"), str) or not data["title"].strip():
        raise ValueError("app_info.json 中的 title 不能为空。")
    version = data.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}", version):
        raise ValueError("app_info.json 中的 version 必须是由点分隔的一到四段数字。")
    parts = tuple(map(int, version.split(".")))
    if any(part > 65535 for part in parts):
        raise ValueError("app_info.json 中的版本号每段不得超过 65535。")
    return data["title"].strip(), version, parts + (0,) * (4 - len(parts))


def load_app_info(path: Path | None = None) -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        from _quickreplay_build_info import TITLE, VERSION

        return TITLE, VERSION

    defaults = ("QuickReplay快速回放_by KOOGG", "开发版")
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
