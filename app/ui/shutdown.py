"""Keep native video windows alive and Qt responsive until SDK work drains."""
from concurrent.futures import ThreadPoolExecutor, wait
from time import monotonic

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import QProgressDialog


def close_session(window, grid, manager, playback=None):
    window.setEnabled(False)
    count = sum(job._running for job in playback.exports._tasks) if playback else 0
    if playback:
        playback.begin_shutdown()
    grid.begin_shutdown()
    manager.begin_shutdown()
    progress = QProgressDialog("", "", 0, 0, window)
    progress.setWindowTitle("正在关闭 QuickReplay")
    progress.setWindowModality(Qt.WindowModality.ApplicationModal)
    progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    progress.setCancelButton(None)
    progress.setMinimumDuration(0)
    started = monotonic()
    with ThreadPoolExecutor(1, thread_name_prefix="session-close") as worker:
        def wait_for(phase, action):
            future = worker.submit(action)
            if not wait([future], timeout=.03).not_done:
                return future.result()
            loop = QEventLoop()
            timer = QTimer(interval=50)
            next_warning = 10

            def tick():
                nonlocal next_warning
                if future.done():
                    loop.quit()
                    return
                elapsed = monotonic() - started
                if elapsed > .35:
                    progress.setLabelText(f"{phase} · 已等待 {elapsed:.0f} 秒")
                    if not progress.isVisible():
                        progress.show()
                if elapsed >= next_warning:
                    snapshot = getattr(manager.sdk, "resource_snapshot", None)
                    details = f" · {snapshot()}" if callable(snapshot) else ""
                    manager.log_emitted.emit("WARN", f"关闭耗时较长 · {phase} · {elapsed:.0f} 秒{details}")
                    next_warning += 30

            timer.timeout.connect(tick)
            timer.start()
            loop.exec()
            timer.stop()
            return future.result()

        try:
            if playback:
                wait_for(f"正在停止回放和 {count} 个导出任务", playback.finish_shutdown)
            wait_for("正在释放实时画面", grid.finish_shutdown)
            manager.shutdown(wait_for)
        finally:
            progress.hide()
            progress.deleteLater()
