"""Session-wide bounded download and single-writer publication pools."""
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from queue import Empty, Queue
from threading import Lock, Thread
import shutil
from time import perf_counter
from app.diagnostics import trace


class ExportSpace:
    """Reserve only bytes still to be written, shared by all jobs on a volume."""
    MARGIN = 64 * 1024 * 1024

    def __init__(self):
        self._lock = Lock()
        self._reserved = {}

    @staticmethod
    def estimate(records, seconds):
        # Weight the bitrate by duration. Overlapping index rows must not
        # inflate the length already merged in RecordingPlan.
        size = duration = 0
        for record in records:
            length = (record.stop_time - record.start_time).total_seconds()
            amount = getattr(record, "file_size", 0)
            if length > 0 and isinstance(amount, int) and amount > 0:
                size += amount
                duration += length
        return int(seconds * size / duration) if duration else 0

    def check(self, key, folder, estimate, written=0, *, complete=False):
        # Allow for MP4 overhead. Without an index use actual file growth.
        total = written if complete else max(estimate, written)
        needed = total + total * 105 // 100 - written
        volume = folder.stat().st_dev
        free = shutil.disk_usage(folder).free
        with self._lock:
            other = sum(n for k, (v, n) in self._reserved.items() if v == volume and k != key)
            if free < needed + other + self.MARGIN:
                raise OSError(f"导出磁盘空间不足，剩余 {free/1048576:.1f} MiB，"
                              f"本路仍需约 {needed/1048576:.1f} MiB，其他任务预留 {other/1048576:.1f} MiB，"
                              f"需保留 {self.MARGIN/1048576:.0f} MiB")
            self._reserved[key] = volume, needed
        return needed, free

    def release(self, key):
        with self._lock:
            self._reserved.pop(key, None)


@dataclass
class _DeviceRate:
    """Compare aggregate transfer rates only while the active set is stable."""
    solo: float = 0
    sampled: float = 0
    since: float = 0
    size: int = 0
    weak: int = 0
    serial_until: float = 0

    def reset(self, now):
        self.since = now
        self.size = self.weak = 0

    def observe(self, active, delta, now):
        self.size += delta
        elapsed = now - self.since
        if elapsed < 10:
            return False
        rate = self.size / elapsed
        if active == 2 and self.solo and now - self.sampled <= 600:
            trace("双路下载测速", solo_mib_s=round(self.solo / 1048576, 2),
                  combined_mib_s=round(rate / 1048576, 2))
        self.since, self.size = now, 0
        if active == 1 and rate:
            self.solo = rate if now - self.sampled > 600 or not self.solo else (self.solo + rate) / 2
            self.sampled = now
        # A dual transfer should improve aggregate throughput. Avoid penalizing
        # lock-only SDK files, an isolated short dip or a stale baseline.
        if active == 2 and now - self.sampled <= 600 and 0 < rate < self.solo * 1.05:
            self.weak += 1
        else:
            self.weak = 0
        if self.weak >= 2 and self.serial_until <= now:
            self.serial_until = now + 120
            self.weak = 0
            return True
        return False


@dataclass
class DownloadTimeout:
    device: object


@dataclass
class DownloadProgress:
    device: object
    delta: int
    log: object
    label: str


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

    def source(self, channel):
        sources = getattr(self.dialog, "sources", None)
        ref = sources.get(channel, ()) if isinstance(sources, dict) else ()
        return self.device(channel), ref[2] if len(ref) >= 3 else channel


class ExportQueue:
    def __init__(self):
        self.space = ExportSpace()
        self.events = Queue()
        self.worker = Thread(target=self._dispatch, name="export-dispatch", daemon=True)
        self.worker.start()

    def submit(self, dialog, start, end, jobs, overwrite):
        batch = _Batch(dialog, start, end, jobs, overwrite)
        dialog.download_events = self.events
        dialog.space = self.space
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
        occupied = set()
        rates = {}
        turns = 0
        last_device = {}
        inflight = {}
        active = 0
        limit = None
        closing = False
        wake = None
        cooldown_expired = object()
        with (ThreadPoolExecutor(2, thread_name_prefix="download") as downloads,
              ThreadPoolExecutor(1, thread_name_prefix="publish") as publisher):
            while not closing or waiting or inflight:
                try:
                    event = self.events.get(timeout=None if wake is None else max(0, wake - perf_counter()))
                except Empty:
                    # Resume a second channel even if the SDK locks its output
                    # and sends no byte progress events during the cooldown.
                    event = cooldown_expired
                wake = None
                if event is None:
                    closing = True
                elif isinstance(event, int):
                    limit = event
                elif isinstance(event, DownloadTimeout):
                    rates[event.device].serial_until = perf_counter() + 120
                elif isinstance(event, DownloadProgress):
                    rate = rates.get(event.device)
                    if rate and rate.observe(busy[event.device], event.delta, perf_counter()):
                        event.log.emit("INFO", f"{event.label} 双路总速度未明显提升，同设备后续下载暂用单路 120 秒")
                elif isinstance(event, _Batch):
                    if getattr(event.dialog, "publish_only", False) is True:
                        if event.future.set_running_or_notify_cancel():
                            ch, path = next(iter(event.jobs.items()))
                            task = publisher.submit(event.dialog._publish, ch, None, path, False)
                            inflight[task] = event, ch, False
                            task.add_done_callback(self.events.put)
                        continue
                    if limit is None:
                        limit = min(2, max(1, event.dialog.download_workers))
                    waiting.extend((event, ch) for ch in event.jobs)
                elif event is not cooldown_expired:
                    batch, ch, downloading = inflight.pop(event)
                    job = batch.dialog
                    active -= int(downloading)
                    if downloading:
                        occupied.remove(batch.source(ch))
                        busy[batch.device(ch)] -= 1
                        rates[batch.device(ch)].reset(perf_counter())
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
                        if downloading and isinstance(exc.__cause__ or exc, TimeoutError):
                            rates[batch.device(ch)].serial_until = perf_counter() + 120
                            job.log_emitted.emit("WARN", f"{job.channels[ch]} 超时，同设备后续下载暂用单路 120 秒")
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
                        return busy[device], batch.turn, last_device.get(device, 0)

                    now = perf_counter()
                    available = (i for i, (b, c) in enumerate(waiting)
                                 if b.source(c) not in occupied and
                                 (not busy[b.device(c)] or rates[b.device(c)].serial_until <= now))
                    index = min(available, key=priority, default=None)
                    if index is None:
                        wake = min((rates[b.device(c)].serial_until for b, c in waiting
                                    if b.source(c) not in occupied and busy[b.device(c)]
                                    and rates[b.device(c)].serial_until > now), default=None)
                        break
                    batch, ch = waiting.pop(index)
                    device = batch.device(ch)
                    if batch.future.cancelled():
                        continue
                    if not batch.future.running() and not batch.future.set_running_or_notify_cancel():
                        continue
                    turns += 1
                    batch.turn = turns
                    last_device[device] = turns
                    occupied.add(batch.source(ch))
                    busy[device] += 1
                    rates.setdefault(device, _DeviceRate()).reset(perf_counter())
                    job = batch.dialog
                    delay = perf_counter() - batch.submitted
                    trace("下载调度", queued_s=round(delay, 2), device_active=busy[device],
                          total_active=active+1, limit=limit,
                          cooldown_s=round(max(0, rates[device].serial_until-now), 1))
                    job.log_emitted.emit("INFO", f"{job.channels[ch]} 下载排队 {delay:.2f} 秒，"
                                         f"同设备 {busy[device]} 路，总计 {active+1}/{limit} 路")
                    task = downloads.submit(job._stage_download, ch, batch.start, batch.end, batch.jobs[ch])
                    active += 1
                    inflight[task] = batch, ch, True
                    task.add_done_callback(self.events.put)
