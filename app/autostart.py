"""QuickReplay startup preference belongs to this Windows account only."""

import sys
import winreg
from pathlib import Path


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "QuickReplay"


def command() -> str:
    executable = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        return f'"{executable}"'
    windowed = executable.with_name("pythonw.exe")
    script = Path(__file__).resolve().parents[1] / "main.py"
    return f'"{windowed if windowed.is_file() else executable}" "{script}"'


def registered_command() -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, VALUE)
    except FileNotFoundError:
        return ""
    if kind != winreg.REG_SZ:
        raise OSError("QuickReplay 启动项类型异常，请检查 Windows 启动设置。")
    return value


def set_enabled(enabled: bool) -> None:
    if enabled:
        target = command()
        if len(target.encode("utf-16-le")) > 520:
            raise OSError("启动路径太长，请将程序移至较短的目录。")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE, 0, winreg.REG_SZ, target)
    elif registered_command() == command():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE)
        except FileNotFoundError:
            pass
