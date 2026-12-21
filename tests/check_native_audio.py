"""Opt-in Windows DLL check. Run from project root: python -m tests.check_native_audio

Each player runs in its own process. Only synthetic media, no recorder or credentials.
"""
import ctypes as c
from array import array
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from PySide6.QtWidgets import QApplication, QWidget

from app.audio_probe import AudioPort, PcmProbe
from app.ffmpeg_helper import find_ffmpeg_executable


def inspect_tone(probe, rate):
    # Inspect synthetic samples only, after the callback has been detached.
    blocks = [array("h", raw) for _, raw in probe.frames.queue]
    if len(blocks) < 3 or not rate:
        return
    samples = sum(len(b)-1 for b in blocks)
    crossings = sum(sum(x < 0 <= y for x, y in zip(b, b[1:])) for b in blocks)
    hz = crossings * rate / samples
    max_step = 2 * 3.142 * 440 * 4500 / rate + 150
    jumps = sum(abs(x[-1]-y[0]) > max_step for x, y in zip(blocks, blocks[1:]))
    print(f"{rate} Hz input, tone {hz:.1f} Hz, abrupt block boundaries {jumps}/{len(blocks)-1}")
    if abs(hz-440) > 15:
        raise RuntimeError("PCM does not match the synthetic 440 Hz signal")
    if rate == 48000:
        check_sink(blocks[0].tobytes() + blocks[1].tobytes() + blocks[2].tobytes())


def check_sink(data):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaDevices
    fmt = QAudioFormat()
    fmt.setSampleRate(48000)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    device = QMediaDevices.defaultAudioOutput()
    if device.isNull() or not device.isFormatSupported(fmt):
        print("Skipped independent output: 48 kHz mono unavailable")
        return
    buf = QBuffer()
    buf.setData(data)
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    sink = QAudioSink(device, fmt)
    sink.setVolume(0)
    sink.start(buf)
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and sink.processedUSecs() < 30000:
            QApplication.processEvents()
            time.sleep(.01)
        print("Independent muted output (us):", sink.processedUSecs())
        if not sink.processedUSecs():
            raise RuntimeError("Independent output stalled")
    finally:
        sink.stop()


def player_check(vendor, filename, rate):
    app = QApplication([])
    surface = QWidget()
    hwnd = c.c_void_p(int(surface.winId()))
    dahua = vendor == "dahua"
    path = next(Path("sdk").rglob("play.dll" if dahua else "PlayCtrl.dll")).resolve()
    with os.add_dll_directory(str(path.parent)):
        player = c.WinDLL(str(path))
        port = c.c_int(-1)
        prefix = "PLAY_" if dahua else "PlayM4_"

        def call(name, *args):
            if not getattr(player, prefix + name)(*args):
                raise RuntimeError(f"{prefix}{name} failed")

        call("GetFreePort" if dahua else "GetPort", c.byref(port))
        audio = AudioPort(player, port.value, dahua=dahua)
        try:
            call("OpenFile", port, filename.encode("mbcs"))
            call("Play", port, hwnd)
            try:
                audio.volume(0)
                time.sleep(.25)
                probe = PcmProbe()
                audio.attach(probe)
                try:
                    if not dahua and rate:
                        audio.sound(True)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        app.processEvents()
                        time.sleep(.015)
                finally:
                    audio.detach(probe)
                frames = getattr(player, prefix + "GetPlayedFrames")(port)
                inspect_tone(probe, rate)
                report = probe.report()
                print(vendor, rate, "video frames", frames, report, flush=True)
                if not 10 < frames < 200 or report.dropped:
                    raise RuntimeError("Video stalled or audio queue overflowed")
                if rate and (report.packets < 3 or not report.peak):
                    raise RuntimeError("No usable audio signal")
                if not rate and report.peak:
                    raise RuntimeError("Unexpected signal in video-only file")
            finally:
                if not dahua and rate:
                    audio.sound(False)
                call("Stop", port)
                call("CloseFile", port)
        finally:
            call("ReleasePort" if dahua else "FreePort", port)


def main():
    if len(sys.argv) == 4:
        player_check(sys.argv[1], sys.argv[2], int(sys.argv[3]))
        return
    failed = []
    with tempfile.TemporaryDirectory() as tmp:
        for rate in (8000, 16000, 48000, 0):
            filename = str(Path(tmp) / f"tone-{rate}.mp4")
            inputs = ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}", "-c:a", "aac"] if rate else []
            subprocess.run([find_ffmpeg_executable(), "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=320x240:rate=25", *inputs, "-t", "5", "-c:v", "libx264",
                            "-bf", "0", "-g", "25", "-movflags", "+faststart", filename], check=True)
            for vendor in ("hik", "dahua"):
                result = subprocess.run([sys.executable, "-m", "tests.check_native_audio", vendor,
                                         filename, str(rate)], timeout=20)
                if result.returncode:
                    failed.append((vendor, rate))
    if failed:
        raise SystemExit(f"Failed cases: {failed}")


if __name__ == "__main__":
    main()
