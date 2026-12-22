"""Regression cases for multi-camera playback, preview reuse and export recovery."""
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from test_client import SimulatedSDK, AppConfig, DeviceConfig, MainWindow, RecordSegment, VideoGridWidget, ExportDialog
from app.preview_budget import PreviewBudget
from app.ffmpeg_helper import _tools


class CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, ready):
        for _ in range(250):
            if ready():
                return
            QTest.qWait(10)
        self.fail("condition did not become true")

    def panel(self, sdk):
        dev = DeviceConfig(name="NVR")
        win = MainWindow(sdk, Mock(), AppConfig(devices=[dev], auto_connect_on_start=False))
        self.addCleanup(win.close)
        win._on_connect_all()
        self.wait_for(lambda: win.device_manager.get_session(dev.id).status == "online")
        win._switch_tab(1, camera=(dev.id, None))
        panel = win.playback_panel
        panel.select_channels(dev.id, (33, 35))
        return panel

    def test_gap_allows_secondary_and_rejoins_primary(self):
        sdk = SimulatedSDK()
        def find(user, channel, start, end):
            spans = [(8, 9), (10, 11)] if channel == 33 else [(8, 11)]
            return [RecordSegment("r", start.replace(hour=a), start.replace(hour=b), 1, 0, False)
                    for a, b in spans]
        sdk.find_recordings = find
        p = self.panel(sdk)
        ready = lambda: len(p._streams) == 2 and all(t.handle >= 0 for t in p._streams)
        self.wait_for(lambda: ready() and len(p._day_by_channel) == 2)
        dst = p._current_time.replace(hour=9, minute=15)
        other = p._secondary_tiles[0].handle
        p._on_timeline_seek(dst)
        self.wait_for(lambda: p._seek_pending is None)
        self.assertEqual(sdk.seeks, [dst])
        self.assertEqual(p._primary_tile.handle, -1)
        self.assertEqual(p._current_time, dst)
        p._on_timeline_seek(dst + timedelta(hours=1))
        self.wait_for(ready)
        self.assertEqual(other, p._secondary_tiles[0].handle)

    def test_slow_index_and_open_do_not_block_pause(self):
        sdk = SimulatedSDK()
        unlock, entered = threading.Event(), threading.Event()
        find, start = sdk.find_recordings, sdk.start_playback_by_time
        def search(user, ch, *args):
            if ch == 33:
                unlock.wait(6)
            return find(user, ch, *args)
        def play(user, ch, *args):
            if ch == 33:
                entered.set()
                unlock.wait(6)
            return start(user, ch, *args)
        sdk.find_recordings = search
        sdk.start_playback_by_time = play
        sdk.playback_control = Mock()
        p = self.panel(sdk)
        self.addCleanup(unlock.set)
        self.wait_for(lambda: entered.is_set() and p._secondary_tiles[0].handle >= 0)
        p._on_pause_clicked()
        self.wait_for(lambda: p._is_paused)
        self.assertFalse(unlock.is_set())
        unlock.set()
        self.wait_for(lambda: p._play_handle >= 0)
        self.assertTrue(p._is_paused)
        self.assertIn(p._play_handle, [c.args[0] for c in sdk.playback_control.call_args_list])

    def test_same_device_drift(self):
        sdk = SimulatedSDK()
        p = self.panel(sdk)
        self.wait_for(lambda: len(p._streams) == 2 and all(t.handle >= 0 for t in p._streams))
        p._osd_timer.stop()
        when = p._current_time + timedelta(minutes=1)
        sdk.playback_osd_time = lambda h: when if h == p._play_handle else when + timedelta(seconds=8)
        for _ in range(3):
            p._next_group_clock = 0
            p._poll_osd_time()
            self.wait_for(lambda: not p._poll_pending)
        self.wait_for(lambda: sdk.seeks == [when])

    def test_swap_retains_hwnd_and_handles(self):
        sdk = SimulatedSDK()
        sdk.preview_last_data = lambda h: 10**10
        grid = VideoGridWidget(sdk, Path(tempfile.gettempdir()), grid_size=4)
        self.addCleanup(grid.shutdown)
        items = [("A","NVR",1,i,str(i)) for i in (33,35)]
        grid.set_playlist_and_play(items)
        self.wait_for(lambda: len(grid._preview_requests) == 2 and all(r.ready for r in grid._preview_requests.values()))
        old = [(r.hwnd,r.handle) for r in (grid._preview_requests[i] for i in range(2))]
        grid.set_playlist_and_play(items[::-1])
        self.assertEqual([(grid.slots[i].surface.decoder_hwnd(),grid.slots[i].assignment.real_handle)
                          for i in range(2)],old[::-1])
        self.assertEqual(sdk.next_handle,2)
        self.assertEqual([w.slot_index for w in grid.slots[:2]], [0,1])

    def test_budget_growth_cooldown_and_expiry(self):
        b = PreviewBudget()
        for i in range(8):
            b.observe("a", .2, i)
        self.assertEqual(b.limit("a",4,8),8)
        self.assertEqual(b.limit("a",2,2),2)
        b.counts(68)
        self.assertEqual(b.limit("a",4,8),4)
        b.overflow("a",70)
        self.assertEqual(b.limit("a",4,8),0)
        b.counts(90)
        self.assertEqual(b.limit("a",4,8),2)

    def test_reuse_only_verified_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.mp4"
            start = datetime(2026,1,1)
            end = start + timedelta(minutes=95)
            def job():
                d = ExportDialog(SimulatedSDK(),1,33,"NVR",start,end,path.parent)
                d.device_id = "stable-device-id"
                d._split_minutes = 30
                return d
            calls = []
            def download(ch, a, b, dest):
                calls.append(a)
                if len(calls) == 4:
                    raise OSError("offline")
                dest.write_bytes(b"good")
            with patch("app.ui.export_dialog.find_ffmpeg_executable", return_value=None):
                first = job()
                first._download = download
                with self.assertRaises(RuntimeError):
                    first._stage_download(33,start,end,path)
                saved = next(path.parent.glob("*.parts"))
                (saved / "part-00001/recording.mp4").write_bytes(b"evil")
                retry = job()
                retry._download = download
                raw = retry._stage_download(33,start,end,path)
                self.assertEqual(calls[4:], [start+timedelta(minutes=n) for n in (30,90)])
                self.assertEqual((raw.parent/"part-00001/recording.mp4").read_bytes(),b"good")
                self.assertEqual(raw.read_bytes(),b"good")

    def test_remux_growth_resets_timeout_and_stall_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"out.mp4"
            with patch("app.ffmpeg_helper.subprocess.Popen") as popen, patch("app.ffmpeg_helper.time.monotonic") as now:
                proc = popen.return_value.__enter__.return_value
                def advance(**kwargs):
                    if not kwargs:
                        return "", ""
                    if not path.exists():
                        path.write_bytes(b"output")
                    raise subprocess.TimeoutExpired("fake", .25)
                proc.stdout.read.return_value = proc.stderr.read.return_value = b""
                proc.wait.side_effect = advance
                now.side_effect = [0, 1, 500, 700, 1101]
                result = _tools("fake",lambda:False)[0]([str(path)])
                self.assertEqual(result.stderr,"封装超时")
                self.assertEqual(now.call_count,5)
                proc.kill.assert_called_once()
