"""Core performance regression tests using only simulated recorders and temporary files."""
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication
from app.dahua_sdk import DahuaSDK, DahuaSDKError
from app.device_sdk import DeviceSDK
from app.export_queue import ExportQueue
from app.hcnetsdk import ChannelInfo, HikSDK, LoginResult
from app.runtime_logs import RuntimeLogs
from app.stream_memory import StreamMemory
from app.ui.export_dialog import ExportDialog
from test_client import SimulatedSDK, simulate_remux

START = datetime(2026, 1, 3, 10)
END = START + timedelta(hours=1)


class PerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def router(self):
        backend = SimulatedSDK()
        sdk = DeviceSDK(backend, None)
        self.addCleanup(sdk.cleanup)
        user = sdk.login("test", 8000, "", "").user_id
        return sdk, backend, user

    def test_cancelled_search_leaves_locked_lane_without_waiting_for_device(self):
        sdk, backend, user = self.router()
        backend.find_recordings = Mock()
        checked = threading.Event()
        cancelled = threading.Event()

        def check():
            checked.set()
            return cancelled.is_set()

        with ThreadPoolExecutor(1) as pool:
            with sdk._session_lock(user, -2):
                pending = pool.submit(sdk.find_recordings, user, 33, START, END, cancelled=check)
                self.assertTrue(checked.wait(2))
                cancelled.set()
                self.assertEqual(pending.result(timeout=1), [])
        backend.find_recordings.assert_not_called()

    def test_failed_logout_rejects_new_stream_and_allows_only_cleanup(self):
        sdk, backend, user = self.router()
        backend.logout = Mock(side_effect=[OSError("busy"), None])
        with self.assertRaises(OSError):
            sdk.logout(user)
        self.assertTrue(sdk.retirement_pending(user))
        self.assertEqual(sdk.resource_snapshot()["retiring"], 1)
        with self.assertRaises(RuntimeError):
            sdk.start_realplay(user, 33, 0, stream_type=1)
        sdk.logout(user)
        self.assertFalse(sdk.retirement_pending(user))
        self.assertEqual(sdk.resource_snapshot()["handles"], 0)

    def test_playback_start_rollback_registers_window_owner(self):
        from app.sdk_errors import PlaybackStopError
        sdk = HikSDK()
        dll = sdk._dll = Mock()
        sdk._require_dll = lambda: dll
        dll.NET_DVR_PlayBackByTime_V40.return_value = 0
        dll.NET_DVR_PlayBackControl_V40.return_value = 0
        dll.NET_DVR_GetLastError.return_value = 10
        dll.NET_DVR_StopPlayBack.side_effect = [False, True]
        router = DeviceSDK(sdk, None)
        self.addCleanup(router.cleanup)
        user = router._register(sdk, 10)
        with self.assertRaises(PlaybackStopError) as caught:
            router.start_playback_by_time(user, 33, START, END, 123)
        self.assertEqual(router.resource_snapshot()["playbacks"], 1)
        router.stop_playback(caught.exception.stream)
        self.assertEqual(router.resource_snapshot()["playbacks"], 0)
        self.assertFalse(sdk._playback_sessions)

    def test_primary_status_arrives_before_slow_channel_on_same_recorder(self):
        from app.ui.playback_panel import PlaybackPanel
        from types import SimpleNamespace
        first, release = threading.Event(), threading.Event()
        seen = []
        master, follower = object(), object()
        streams = [(tile, SimpleNamespace(camera=("D", 1, n))) for n, tile in enumerate((follower, master))]

        def read(item):
            if item[0] is follower:
                release.wait(3)
            return (item[0],)

        def deliver(rows, error):
            seen.extend(row[0] for row in rows)
            first.set()

        with ThreadPoolExecutor(1) as pool:
            owner = SimpleNamespace(_status_devices=pool, _poll_pending=set(), MAX_CHANNELS=9,
                                    _playback_finished=SimpleNamespace(emit=lambda cb, *args: cb(*args)))
            try:
                PlaybackPanel._poll_devices(owner, streams, read, deliver, primary=master)
                self.assertTrue(first.wait(1))
                self.assertEqual(seen, [master])
                self.assertEqual(owner._poll_pending, {"D"})
            finally:
                release.set()
        self.assertEqual(seen, [master, follower])
        self.assertFalse(owner._poll_pending)

    def test_early_hik_packet_survives_handle_registration(self):
        from app.preview_activity import PreviewActivity, PreviewMonitor
        monitor = PreviewMonitor()
        old, new = PreviewActivity(1), PreviewActivity(2)
        monitor.register(4, old)
        monitor.begin(new)
        monitor.data(4, new.token)
        self.assertEqual(old.last, 0)
        monitor.register(4, new)
        monitor.finish(new)
        callback = Mock()
        monitor.on_first_data(4, callback)
        monitor.data(4, old.token)
        monitor.data(4, new.token)
        callback.assert_called_once_with()
        self.assertGreater(monitor.last_data(4), 0)

    def test_slow_sdk_init_does_not_reduce_device_capacity(self):
        from app.ui.video_grid import VideoGridWidget, _PreviewStart
        from app.preview_budget import PreviewBudget
        grid = Mock(_budget=PreviewBudget(), _sub_timeout=1.5)
        req = _PreviewStart(("a", "nvr", 1, 33, "channel"), 1, 0, 0, pull_started=10, opened=12.5)
        VideoGridWidget._record_payload(grid, req, 12.6)
        self.assertEqual(grid._budget.limit("a", 4), 4)
        VideoGridWidget._record_payload(grid, req, 16.7)
        self.assertEqual(grid._budget.limit("a", 4), 2)
        self.assertEqual(grid._budget.limit("b", 4), 4)

    def test_rate_backoff_needs_stable_comparable_windows(self):
        from app.export_queue import _DeviceRate
        rate = _DeviceRate()
        self.assertFalse(rate.observe(1, 100, 10))
        rate.reset(10)
        self.assertFalse(rate.observe(2, 150, 20))
        self.assertFalse(rate.observe(2, 100, 30))
        self.assertTrue(rate.observe(2, 100, 40))
        self.assertEqual(rate.serial_until, 160)
        rate.reset(700)
        self.assertFalse(rate.observe(2, 50, 710))
        self.assertFalse(rate.observe(2, 50, 720))

    def test_timeout_isolates_one_recorder_without_blocking_another(self):
        queue = ExportQueue()
        entered, release = threading.Event(), threading.Event()
        order = []
        job = Mock(download_workers=1, batch=True, sources={1:("a",), 2:("a",), 3:("a",), 4:("b",)})
        job.channels = dict.fromkeys(job.sources, "camera")
        def stage(ch, *args):
            order.append(ch)
            if ch == 1:
                raise TimeoutError()
            if ch == 2:
                entered.set()
                release.wait(3)
            return None
        job._stage_download.side_effect = stage
        try:
            queue.submit(job, START, END, {1: Path("a")}, False).result(2)
            a = queue.submit(job, START, END, {2: Path("b"), 3: Path("c")}, False)
            self.assertTrue(entered.wait(2))
            queue.set_limit(2)
            queue.submit(job, START, END, {4: Path("d")}, False).result(2)
            self.assertEqual(order, [1, 2, 4])
            release.set()
            a.result(2)
            self.assertEqual(order[-1], 3)
        finally:
            release.set()
            queue.shutdown()

    def test_month_cache_refreshes_tail_then_expires(self):
        from datetime import date
        from types import SimpleNamespace
        from app.ui.playback_panel import PlaybackPanel, _MonthEntry
        class Today(date):
            @classmethod
            def today(cls):
                return cls(2026, 1, 21)
        first, last = datetime(2026, 1, 1), datetime(2026, 1, 31, 23, 59, 59)
        key = ("a", 1, 33, first, last)
        previous = _MonthEntry({date(2026, 1, 3), date(2026, 1, 20)}, date(2026, 1, 20), 100, 100)
        self.assertFalse(previous.fresh(Today.today(), last.date(), 101))
        from app.permissions import Level
        panel = SimpleNamespace(level=Level.PLAYBACK, channel_guard=None,
                                _closing=False, _inflight={}, _search_jobs={}, sdk=Mock(),
                                log_emitted=Mock(), _search_finished=Mock(), _search_pool=Mock())
        panel.sdk.supports_search_cancel = False
        panel.sdk.find_recordings.return_value = [SimpleNamespace(start_time=datetime(2026, 1, 21, 1),
                                                                   stop_time=datetime(2026, 1, 21, 2))]
        panel._search_pool.submit.side_effect = lambda run: run()
        with patch("app.ui.playback_panel.date", Today), patch("app.ui.playback_panel.time.monotonic", return_value=200):
            PlaybackPanel._submit_search(panel, "month", key, previous=previous)
        panel.sdk.find_recordings.assert_called_once_with(1, 33, datetime(2026, 1, 19), datetime(2026, 1, 21, 23, 59, 59))
        result = panel._search_finished.emit.call_args.args[3]
        self.assertEqual(result.days, {date(2026, 1, 3), Today.today()})
        self.assertTrue(result.fresh(Today.today(), last.date(), 319))
        self.assertFalse(result.fresh(Today.today(), last.date(), 320))
        self.assertEqual(result.full_scan, 100)
        result.updated = 1899
        self.assertFalse(result.fresh(Today.today(), last.date(), 1900))

    def test_hik_pair_and_reject_fallback(self):
        sdk, backend, user = self.router()
        backend.parallel_day_search = True
        entered, release = threading.Event(), threading.Event()
        calls = []

        def find(handle, channel, start, end):
            calls.append(channel)
            if channel == 33:
                entered.set()
                release.wait(3)
            elif channel == 34 and calls.count(34) == 1:
                release.set()
                raise IOError("busy")
            return [channel]

        backend.find_recordings = find
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(sdk.find_recordings, user, 33, START, END)
            self.assertTrue(entered.wait(1))
            second = pool.submit(sdk.find_recordings, user, 34, START, END)
            self.assertEqual(second.result(2), [34])
            self.assertEqual(first.result(1), [33])
        self.assertEqual(calls, [33, 34, 34])
        self.assertEqual(sdk.day_capacity(user), 1)

    def test_channel_37_never_blocks_33_and_busy_poll_skips(self):
        sdk, backend, user = self.router()
        handle = sdk.start_playback_by_time(user, 33, START, END, 1)
        entered, release = threading.Event(), threading.Event()
        def block(*args):
            entered.set()
            release.wait(3)
            return 101
        backend.start_playback_by_time = block
        with ThreadPoolExecutor(2) as pool:
            try:
                pool.submit(sdk.start_playback_by_time, user, 37, START, END, 2)
                self.assertTrue(entered.wait(1))
                pool.submit(sdk.playback_seek_time, handle, START).result(1)
                self.assertEqual(backend.seeks, [START])
                with sdk._stream_lock(handle):
                    self.assertIsNone(pool.submit(sdk.try_playback_status, handle, True, True).result(1))
            finally:
                release.set()

    def test_dahua_seek_retains_synchronous_error_until_next_success(self):
        sdk = DahuaSDK()
        lib = sdk._dll = Mock()
        lib.CLIENT_PlayBackByTimeEx.return_value = 7
        h = sdk.start_playback_by_time(1, 5, START, END, 12)
        callback, token = lib.CLIENT_PlayBackByTimeEx.call_args.args[5:7]

        def seek(*args):
            callback(h, 100, 0xfffffffe, token)
            return True

        lib.CLIENT_SeekPlayBack.side_effect = seek
        sdk.playback_seek_time(h, START)
        self.assertEqual(sdk.playback_progress(h), 200)
        lib.CLIENT_GetLastError.return_value = 23
        lib.CLIENT_SeekPlayBack.side_effect = [False, True]
        with self.assertRaises(DahuaSDKError):
            sdk.playback_seek_time(h, START)
        self.assertEqual(sdk.playback_progress(h), 200)
        sdk.playback_seek_time(h, START)
        self.assertEqual(sdk.playback_progress(h), 0)
        sdk.stop_playback(h)

    def test_dahua_offset_is_relative_to_original_start(self):
        sdk = DahuaSDK()
        lib = sdk._dll = Mock()
        lib.CLIENT_PlayBackByTimeEx.return_value = 2**35
        lib.CLIENT_SeekPlayBack.return_value = True
        h = sdk.start_playback_by_time(1, 5, START, END, 12)
        for seconds in (600, 10):
            sdk.playback_seek_time(h, START + timedelta(seconds=seconds))
            lib.CLIENT_SeekPlayBack.assert_called_with(h, seconds, 0xffffffff)
        lib.CLIENT_SeekPlayBack.return_value = False
        lib.CLIENT_GetLastError.return_value = 23
        with self.assertRaises(DahuaSDKError):
            sdk.playback_seek_time(h, START)
        with self.assertRaises(NotImplementedError):
            sdk.playback_seek_time(h, END)
        sdk.stop_playback(h)
        self.assertNotIn(("play", h), sdk._callbacks)
        self.assertFalse(sdk._states)

    def test_device_index_sub_overrides_four_missing_and_expires(self):
        memory = StreamMemory()
        with patch("app.stream_memory.time", return_value=1) as clock:
            for n in range(4):
                memory.observe("a", n, sub=False, missing=True)
            memory.observe("b", 4, sub=True)
            self.assertTrue(memory.main_preferred("a", 5))
            memory.observe("a", 4, sub=True)
            self.assertFalse(memory.main_preferred("a", 5))
            memory.forget_device("a")
            self.assertNotIn("a", memory._hints)
            for n in range(4):
                memory.observe("a", n, sub=False, missing=True)
            clock.return_value += memory.DAY
            self.assertFalse(memory.main_preferred("a", 5))
            memory.clear()
            self.assertFalse(memory._hints)

    def test_backlog_only_reads_eight_picture_names(self):
        channels = [ChannelInfo(n, f"通道{n}", display_index=n) for n in range(1, 23)]
        login = LoginResult(1,"serial",22,1,0,33,channels,names_pending=True)
        sdk = HikSDK()
        with patch.object(sdk, "_require_dll", return_value=Mock()), patch.object(
                sdk, "enumerate_channels", return_value=channels) as enum, patch.object(
                sdk, "_get_piccfg_channel_name", return_value="Camera A") as get:
            sdk.refresh_channels(1,login)
            self.assertEqual(len(enum.call_args.kwargs["retry_picture_names"]), 8)
            self.assertEqual(len(login.name_backlog), 14)
            login.channels = sdk.refresh_channels(1,login)
            self.assertEqual(get.call_count, 8)
            sdk.refresh_channels(1,login)
            self.assertEqual(get.call_count, 14)
            self.assertEqual(enum.call_count, 1)

    def test_success_skips_hash_failure_preserves_verified_slices(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/"video.mp4"
            job = ExportDialog(SimulatedSDK(),1,33,"NVR",START,END,target.parent)
            job._split_minutes = 30
            job.device_id = "a"
            job._download = lambda ch, a, b, dest: dest.write_bytes(b"video")
            with patch("app.ui.export_dialog.find_ffmpeg_executable",return_value="fake"), patch(
                    "app.ui.export_dialog.probe_segment",return_value=None), patch(
                    "app.ui.export_dialog.remux_to_mp4",side_effect=simulate_remux), patch(
                    "app.export_checkpoint._digest", side_effect=AssertionError("extra read")):
                self.assertEqual(job._export_one(33,START,END,target,False)[0],target)
            with patch("app.ui.export_dialog.find_ffmpeg_executable", return_value=None):
                self.assertIsNone(job._export_one(33,START,END,target,False)[0])
            saved = next(target.parent.glob("*.parts"))
            self.assertTrue((saved/"resume.json").is_file())
            job._download = Mock(side_effect=AssertionError("unexpected download"))
            with patch("app.ui.export_dialog.find_ffmpeg_executable", return_value=None):
                self.assertTrue(job._stage_download(33,START,END,target).is_file())

    def test_volume_size_counts_only_current_download(self):
        from app.ui.export_dialog import _volume_bytes
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "recording.mp4"
            raw.write_bytes(b"123")
            raw.with_name("recording_1.mp4").write_bytes(b"45")
            raw.with_name("recording_backup.mp4").write_bytes(b"ignored")
            self.assertEqual(_volume_bytes(raw), 5)

    def test_scheduler_resumes_after_cooldown_without_progress_events(self):
        from app.export_queue import _DeviceRate, perf_counter
        release, second = threading.Event(), threading.Event()
        job = Mock(download_workers=2, batch=True, sources={1:("a",), 2:("a",)})
        job.channels = dict.fromkeys(job.sources, "camera")
        def stage(ch, *args):
            if ch == 1:
                release.wait(4)
            else:
                second.set()
        job._stage_download.side_effect = stage
        with patch("app.export_queue._DeviceRate", side_effect=lambda: _DeviceRate(serial_until=perf_counter()+.2)):
            queue = ExportQueue()
            try:
                queue.submit(job, START, END, dict.fromkeys(job.sources, Path("test.mp4")), False)
                self.assertFalse(second.wait(.05))
                self.assertTrue(second.wait(2))
            finally:
                release.set()
                queue.shutdown()

    def test_scheduler_rotates_batches_and_recorders(self):
        queue = ExportQueue()
        release, entered = threading.Event(), threading.Event()
        order = []
        def job(sources):
            d = Mock(download_workers=1, device_id="a", sources=sources, batch=True)
            d.channels = dict.fromkeys(sources, "camera")
            def stage(ch, *args):
                order.append(ch)
                if ch == 1:
                    entered.set()
                    release.wait(4)
                return None
            d._stage_download.side_effect = stage
            return queue.submit(d, START, END, dict.fromkeys(sources, Path("test.mp4")), False)
        try:
            a = job({1:("a",),2:("a",),3:("c",)})
            self.assertTrue(entered.wait(2))
            b = job({4:("b",)})
            release.set()
            a.result(3)
            b.result(3)
            self.assertEqual(order, [1,4,3,2])
        finally:
            release.set()
            queue.shutdown()

    def test_log_shutdown_flushes_burst(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = RuntimeLogs(Path(tmp))
            logs.start(Mock(log_dir=None))
            for index in range(250):
                logs.write("INFO", f"item-{index}")
            logs.close()
            lines = [line for p in logs.app_dir.glob("client-*") for line in p.read_text("utf8").splitlines()]
            self.assertEqual(len(lines), 250)
            self.assertTrue(any(line.endswith("item-249") for line in lines))

    def test_queries_prioritize_other_devices_and_do_not_starve_slow_recorders(self):
        from app.ui.playback_panel import PlaybackPanel
        from types import SimpleNamespace
        submitted = []
        panel = SimpleNamespace(
            _running_days={}, _search_jobs={},
            _queued_searches={str(i): (u, i) for i, u in enumerate((1, 1, 1, 2, 2, 3))},
            sdk=SimpleNamespace(day_capacity=lambda h: 1 if h == 2 else 2),
            _search_pool=SimpleNamespace(submit=submitted.append),
        )
        PlaybackPanel._dispatch_days(panel)
        self.assertEqual(submitted, [0, 3, 5, 1])
        del panel._running_days["3"]
        PlaybackPanel._dispatch_days(panel)
        self.assertEqual(submitted[-1], 4)

    def test_clock_read_waits_for_metadata_but_sync_is_not_implicitly_queued(self):
        from app.device_manager import DeviceManager, _DeviceWatch
        from app.config import DeviceConfig
        sdk = SimulatedSDK()
        manager = DeviceManager(sdk)
        self.addCleanup(manager.shutdown)
        device = DeviceConfig(name="test")
        login = sdk.login("test")
        watch = _DeviceWatch(device, None, login, probing=True)
        manager._watches[device.id] = watch
        manager._jobs.add(device.id)
        manager.request_device_clock(device.id)
        self.assertTrue(watch.clock_waiting)
        with self.assertRaises(RuntimeError):
            manager.request_device_clock(device.id, synchronize=True)
        with patch.object(manager, "_submit_job") as submit:
            manager._on_job_finished(device.id, watch, "probe", login.channels, None)
            self.assertEqual(submit.call_args.args[1], "clock-read")
            self.assertFalse(watch.clock_waiting)
