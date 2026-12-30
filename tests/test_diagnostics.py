from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from app import diagnostics
from app.ffmpeg_helper import _tools, find_ffmpeg_executable, remux_to_mp4
from app.media_timing import timeline_error, track_lengths
from app.runtime_logs import RuntimeLogs


class DiagnosticsTests(unittest.TestCase):
    def test_dahua_status_diagnostics(self):
        from app.dahua_sdk import DahuaSDK
        from app.hcnetsdk import ChannelInfo, LoginResult

        sdk = DahuaSDK()
        sdk._dll = Mock()
        sdk._channel_names = Mock(return_value={})
        def query(handle, kind, request, output, unused, timeout):
            result = output._obj
            rows = [(0, 2), (1, 1), (2, 0), (3, 99), (0, 2)] if request._obj.all else []
            result.count = len(rows)
            for item, (number, state) in zip(result.items[:len(rows)], rows):
                item.channel, item.state = number, state
            return True

        sdk._dll.CLIENT_QueryDevInfo.side_effect = query
        login = LoginResult(7, "private-serial", 0, 0, 5, 0, [
            ChannelInfo(n, "private-label", True, display_index=n+1, status_known=True)
            for n in range(5)])
        sdk._confirmed_at[7] = {3: 10, 4: 90}
        with patch.object(diagnostics, "_sink", Mock()) as sink, patch("app.dahua_sdk.monotonic", return_value=100):
            sdk.refresh_channels(7, login)
            sdk._dll.CLIENT_QueryDevInfo.side_effect = None
            sdk._dll.CLIENT_QueryDevInfo.return_value = False
            sdk._dll.CLIENT_GetLastError.return_value = 0x8000004F
            for _ in range(3):
                sdk._channel_states(7, 5)
            logs = "\n".join(call.args[1] for call in sink.write.call_args_list)
            for field in ("invalid=1", "duplicates=1", "missing=[4, 5]", "unknown=[3]",
                          "connecting=[2]", "expired=[4]", "cached=[5]", "code=0x8000004F", "退避中"):
                self.assertIn(field, logs)
            self.assertNotIn("private", logs)

    def test_opt_in_archive_and_retention(self):
        with TemporaryDirectory() as temp, patch.object(diagnostics, "_sink", None), patch.object(diagnostics, "directory", None):
            logs = RuntimeLogs(Path(temp))
            diagnostics.configure(logs, False)
            diagnostics.trace("disabled")
            self.assertFalse(diagnostics.files(logs.app_dir))
            diagnostics.configure(logs, True)
            logs.write("INFO", "private client message")
            diagnostics.trace("download", task="abc", code="0x80000409")
            diagnostics.configure(logs, False)
            diagnostics.trace("disabled")
            today = datetime.now().date().isoformat()
            archive = Path(temp) / "diagnostics.zip"
            diagnostics.archive(archive, today, today)
            with ZipFile(archive) as data:
                content = b"".join(data.read(name) for name in data.namelist())
                self.assertIn(b"0x80000409", content)
                self.assertNotIn(b"private", content)
                self.assertNotIn(b"disabled", content)
            old = logs.app_dir / "debug-2020-01-01-000000.log"
            old.write_text("old")
            os.utime(old, (1, 1))
            diagnostics.prune(logs.app_dir, datetime.now())
            self.assertFalse(old.exists())
            with patch.object(diagnostics, "LIMIT", 1):
                diagnostics.prune(logs.app_dir, datetime.now())
            self.assertFalse(diagnostics.files(logs.app_dir))

    def test_short_container_and_gaps(self):
        self.assertTrue(timeline_error(600, 1, 1, {"vide": [1]}))
        self.assertTrue(timeline_error(600, 480, 480, {"vide": [480]}))
        self.assertFalse(timeline_error(600, 480, 480, {"vide": [480]}, covered=480))

    def test_progress_and_stall(self):
        with TemporaryDirectory() as temp:
            output = Path(temp) / "test.mp4"
            clock = [0]
            calls = []

            class Process:
                from io import BytesIO
                stdout, stderr = BytesIO(), BytesIO()
                pid = 123
                returncode = 0

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    if clock[0] >= 800:
                        return "", ""
                    output.with_suffix(".progress").write_text("out_time_us=5000000\nspeed=2x\n")
                    clock[0] = {0: 1, 1: 65, 65: 185, 185: 800}[clock[0]]
                    raise subprocess.TimeoutExpired("ffmpeg", timeout)

                def kill(self):
                    self.returncode = -1

            with patch("app.ffmpeg_helper.time.monotonic", side_effect=lambda: clock[0]), patch(
                    "app.ffmpeg_helper.subprocess.Popen", return_value=Process()):
                run, _ = _tools("ffmpeg", lambda: False, lambda pct, msg: calls.append((pct, msg)))
                result = run([str(output)], duration=10)
            self.assertEqual(result.stderr, "封装超时")
            self.assertEqual(calls[1][0], 93)
            self.assertIn("预计剩余", calls[1][1])
            self.assertIn("进度异常", calls[2][1])
            self.assertIn("可能停滞", calls[3][1])

    def test_real_mp4_tracks_and_publication(self):
        exe = find_ffmpeg_executable()
        if not exe:
            self.skipTest("FFmpeg unavailable")
        with TemporaryDirectory() as temp:
            root = Path(temp)
            src, out = root / "recording.mp4", root / "output.mp4"
            for seconds in (1, 12):
                subprocess.run([exe, "-v", "error", "-y", "-f", "lavfi", "-i",
                                f"color=size=96x64:rate=10:duration={seconds}", "-f", "lavfi",
                                "-i", "anullsrc=duration=12", "-c:v", "mpeg4", "-c:a", "aac",
                                str(src)], check=True, timeout=20)
                self.assertAlmostEqual(track_lengths(src)["vide"][0], seconds, places=1)
                stages = []
                out.write_bytes(b"original")
                with patch.object(diagnostics, "_sink", RuntimeLogs(root)):
                    ok, detail = remux_to_mp4(src, out, ffmpeg_exe=exe, vendor="dahua", requested_seconds=12, task="test",
                                               progress=lambda pct, msg: stages.append(pct))
                logs = "".join(p.read_text(encoding="utf8") for p in diagnostics.files(root / "logs"))
                self.assertIn("dts_pts_duration=[(", logs)
                self.assertNotIn(str(root), logs)
                self.assertEqual(ok, seconds == 12, detail)
                self.assertIn(88, stages)
                self.assertIn(98, stages)
                if not ok:
                    self.assertIn("视频轨道", detail)
                    self.assertEqual(out.read_bytes(), b"original")
                else:
                    self.assertEqual(stages[-1], 99)
                self.assertTrue(src.exists())
                self.assertFalse(list(root.glob("*.progress")))
