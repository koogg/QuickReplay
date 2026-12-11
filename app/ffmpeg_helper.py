from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable


def find_ffmpeg_executable() -> str | None:
    """Locate a usable ffmpeg.exe from imageio-ffmpeg, PATH, or local folders."""
    if getattr(sys, "frozen", False):
        bundled = Path(sys._MEIPASS) / "tools" / "ffmpeg.exe"
        return str(bundled) if bundled.is_file() else None

    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass

    which_exe = shutil.which("ffmpeg")
    if which_exe:
        return which_exe

    base_dir = Path(__file__).resolve().parent.parent
    candidates = [
        base_dir / "ffmpeg" / "bin" / "ffmpeg.exe",
        base_dir / "ffmpeg.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def remux_to_mp4(
    input_path: Path,
    output_path: Path,
    ffmpeg_exe: str | None = None,
    log_cb: Callable[[str], None] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """Copy video and retain every audio track in a compatible MP4."""
    exe = ffmpeg_exe or find_ffmpeg_executable()
    if not exe:
        return False, "未找到 FFmpeg，无法确认音轨"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".remux_{output_path.stem}.mp4")
    base = [
        exe, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path), "-map", "0:v:0", "-c:v", "copy",
    ]

    def convert(audio_args: list[str]) -> subprocess.CompletedProcess:
        # No +faststart here: relocating the moov atom rewrites the whole export and
        # roughly doubles local I/O on multi-GB recordings. Plain MP4 plays fine locally.
        cmd = [*base, *audio_args, str(tmp_out)]
        options = dict(text=True, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if cancelled is None:
            return subprocess.run(cmd, capture_output=True, timeout=600, **options)
        deadline = time.monotonic() + 600
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
            while True:
                if cancelled() or time.monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    return subprocess.CompletedProcess(cmd, process.returncode, "", "已取消导出" if cancelled() else "封装超时")
                try:
                    stdout, stderr = process.communicate(timeout=0.25)
                    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue

    try:
        if log_cb:
            log_cb("正在保留录像音轨并转为 AAC")
        result = convert(["-map", "0:a", "-c:a", "aac"])
        has_audio = True
        if result.returncode != 0 and "0:a" in result.stderr and "matches no streams" in result.stderr:
            has_audio = False
            result = convert([])
        if result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            tmp_out.replace(output_path)
            if has_audio:
                return True, "已导出 MP4，音轨已转为 AAC"
            return True, "已导出 MP4，源录像未检测到音轨"
        detail = (result.stderr or result.stdout).strip()
        return False, f"MP4 封装失败：{detail or result.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"MP4 封装失败：{exc}"
    finally:
        tmp_out.unlink(missing_ok=True)
