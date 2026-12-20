"""Session-wide bounded download and single-writer publication pools."""
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from queue import Queue
from threading import Thread
from time import perf_counter


@dataclass
class _Batch:
    dialog: object
    start: object
    end: object
    jobs: dict
    overwrite: bool
    future: Future = field(default_factory=Future)
    results: list = field(default_factory=list)
    submitted: float = field(default_factory=perf_counter)
    turn: int = 0

    def device(self, channel):
        sources = getattr(self.dialog, "sources", None)
        if isinstance(sources, dict) and channel in sources:
            return sources[channel][0]
        return getattr(self.dialog, "device_id", "") or id(self.dialog)


class ExportQueue:
    def __init__(self):
        self.events = Queue()
        self.worker = Thread(target=self._dispatch, name="export-dispatch", daemon=True)
        self.worker.start()

    def submit(self, dialog, start, end, jobs, overwrite):
        batch = _Batch(dialog, start, end, jobs, overwrite)
        self.events.put(batch)
        return batch.future

    def set_limit(self, count):
        self.events.put(min(2, max(1, int(count))))

    def shutdown(self):
        # The center has already requested cooperative cancellation on every job.
        self.events.put(None)
        self.worker.join()

    def _dispatch(self):
        waiting = []
        busy = Counter()
        turns = 0
        last_device = {}
        inflight = {}
        active = 0
        limit = None
        closing = False
        with (ThreadPoolExecutor(2, thread_name_prefix="download") as downloads,
              ThreadPoolExecutor(1, thread_name_prefix="publish") as publisher):
            while not closing or waiting or inflight:
                event = self.events.get()
                if event is None:
                    closing = True
                elif isinstance(event, int):
                    limit = event
                elif isinstance(event, _Batch):
                    if limit is None:
                        limit = min(2, max(1, event.dialog.download_workers))
                    waiting.extend((event, ch) for ch in event.jobs)
                else:
                    batch, ch, downloading = inflight.pop(event)
                    job = batch.dialog
                    active -= int(downloading)
                    if downloading:
                        busy[batch.device(ch)] -= 1
                    try:
                        result = event.result()
                        if downloading and result is not None:
                            task = publisher.submit(job._publish, ch, result, batch.jobs[ch], batch.overwrite)
                            inflight[task] = batch, ch, False
                            task.add_done_callback(self.events.put)
                            # Refill immediately even while the publication is running.
                            message = None
                        else:
                            path, message = result or (None, "已取消导出")
                    except Exception as exc:
                        path, message = None, f"导出失败：{exc}"
                    if message is not None:
                        batch.results.append((ch, path, message))
                        if job.batch:
                            job._progress.emit(ch, 100, f"{message} · {path.name}" if path else message)
                        if len(batch.results) == len(batch.jobs):
                            batch.future.set_result(None)
                            job._finished.emit(batch.results)
                # Each completed raw stream counts until it has been published.
                while waiting and active < limit and len(inflight) < 4:
                    def priority(index):
                        batch, channel = waiting[index]
                        device = batch.device(channel)
                        return batch.turn, busy[device], last_device.get(device, 0)

                    batch, ch = waiting.pop(min(range(len(waiting)), key=priority))
                    if batch.future.cancelled():
                        continue
                    if not batch.future.running() and not batch.future.set_running_or_notify_cancel():
                        continue
                    turns += 1
                    batch.turn = turns
                    device = batch.device(ch)
                    last_device[device] = turns
                    busy[device] += 1
                    job = batch.dialog
                    delay = perf_counter() - batch.submitted
                    job.log_emitted.emit("INFO", f"{job.channels[ch]} 下载排队 {delay:.2f} 秒")
                    task = downloads.submit(job._stage_download, ch, batch.start, batch.end, batch.jobs[ch])
                    active += 1
                    inflight[task] = batch, ch, True
                    task.add_done_callback(self.events.put)
