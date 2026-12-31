"""Only structured technical data belongs here. No raw SDK/FFmpeg messages or paths."""
import ctypes as c
import threading
from datetime import timedelta
from zipfile import ZipFile, ZIP_DEFLATED

_sink = None
directory = None
LIMIT = 500 * 1024 * 1024


class _Memory(c.Structure):
    _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32)] + [
        (name, c.c_size_t) for name in ("peak", "working", "peakPaged", "paged",
                                      "peakNonPaged", "nonPaged", "page", "peakPage", "private")]


def process_resources():
    # Pseudo-handle for the current process, no ownership to release.
    if not hasattr(c, "windll"):
        return {}
    process = c.c_void_p(-1)
    memory = _Memory(c.sizeof(_Memory))
    handles = c.c_uint32()
    if not c.windll.psapi.GetProcessMemoryInfo(process, c.byref(memory), memory.size):
        return {}
    if not c.windll.kernel32.GetProcessHandleCount(process, c.byref(handles)):
        return {}
    return dict(private=memory.private, working=memory.working, handles=handles.value,
                threads=threading.active_count(), gdi=c.windll.user32.GetGuiResources(process, 0),
                user=c.windll.user32.GetGuiResources(process, 1))


def configure(logs, enabled):
    global _sink, directory
    directory = logs.app_dir
    _sink = logs if enabled else None
    trace("调试模式已开启")


def enabled():
    return _sink is not None


def trace(event, **fields):
    sink = _sink
    if sink is not None:
        sink.write("DEBUG", event + " " + " ".join(f"{k}={v}" for k, v in fields.items()))


def files(root):
    if root.is_symlink() or root.is_junction():
        return []
    return sorted(p for p in root.glob("debug-????-??-??-??????.log")
                  if not p.is_symlink() and p.is_file())


def prune(root, now):
    total = 0
    for path in reversed(files(root)):
        try:
            stat = path.stat()
            if stat.st_mtime < (now - timedelta(days=7)).timestamp() or total + stat.st_size > LIMIT:
                path.unlink()
            else:
                total += stat.st_size
        except OSError:
            continue
    return total


def archive(destination, first, last):
    if not directory:
        raise ValueError("日志目录尚未初始化")
    entries = [p for p in files(directory) if first <= p.name[6:16] <= last]
    if not entries:
        raise ValueError("所选日期没有调试日志")
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as zip_file:
        for path in entries:
            zip_file.write(path, path.name)
