from __future__ import annotations

import re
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
    parts: tuple[Path, ...] = (),
    verify_frame: bool = False,
) -> tuple[bool, str]:
    """Copy video and retain every audio track in a compatible MP4."""
    exe = ffmpeg_exe or find_ffmpeg_executable()
    if not exe:
        return False, "未找到 FFmpeg，无法确认音轨"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".remux_{output_path.stem}.mp4")
    base = [exe, "-y", "-nostdin", "-hide_banner"]
    manifest = tmp_out.with_suffix(".ffconcat")

    def run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
        cmd = [*base, *args]
        options = dict(text=True, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if cancelled is None:
            return subprocess.run(cmd, capture_output=True, timeout=timeout, **options)
        deadline = time.monotonic() + timeout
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

    def inspect(path: Path):
        # The distribution includes ffmpeg but no separate ffprobe executable.
        # Only scan input headers. Ignore output mapping and container metadata.
        report = run(["-i", str(path)], timeout=30).stderr
        streams = re.findall(r"^\s*Stream #0:[^\n]*?: (Video|Audio): ([^\r\n]+)", report, re.M)
        audio = [text.split()[0] for kind, text in streams if kind == "Audio"]
        signature = []
        for kind, text in streams:
            # Bit rate can change between consecutive parts of the same camera.
            signature.append((kind, re.split(r", \d+ kb/s|, \d+(?:\.\d+)? fps", text)[0]))
        duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", report)
        seconds = (int(duration[1])*3600 + int(duration[2])*60 + float(duration[3])) if duration else None
        return signature, audio, seconds

    try:
        if cancelled and cancelled():
            return False, "已取消导出"
        signature, audio, duration = inspect(input_path)
        source = ["-i", str(input_path)]
        if parts:
            if not duration or not any(kind == "Video" for kind, _ in signature):
                return False, "无法确认首段录像的时长或视频格式"
            lines = ["ffconcat version 1.0"]
            for index, part in enumerate((input_path, *parts)):
                if cancelled and cancelled():
                    return False, "已取消导出"
                relative = part.relative_to(manifest.parent).as_posix()
                if not re.fullmatch(r"(?:part-\d+/)?recording(?:_\d+)?\.mp4", relative, re.I):
                    return False, "录像分片名称异常"
                if index:
                    other, _, seconds = inspect(part)
                    if other != signature or not seconds:
                        return False, "录像分片格式不一致或时长未知"
                    duration += seconds
                lines.append(f"file '{relative}'")
            manifest.write_text("\n".join(lines) + "\n", encoding="ascii")
            source = ["-xerror", "-f", "concat", "-safe", "1", "-i", str(manifest)]

        # Optional mapping covers silent recordings without a failed first encode.
        codec = ["-c:a", "aac"]
        for i, name in enumerate(audio):
            if name == "aac":
                codec.extend([f"-c:a:{i}", "copy"])
        if log_cb:
            log_cb("正在封装 MP4，保留视频及兼容的 AAC 音轨")
        args = ["-loglevel", "error", *source, "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy"]
        result = run([*args, *codec, str(tmp_out)])
        copied = "copy" in codec
        if result.returncode and copied and not (cancelled and cancelled()):
            tmp_out.unlink(missing_ok=True)
            result = run([*args, "-c:a", "aac", str(tmp_out)])
            copied = False
        if result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            if parts:
                output, tracks, length = inspect(tmp_out)
                if (not output or len(tracks) != len(audio) or not length
                        or abs(length - duration) > max(1, duration * 0.002)):
                    return False, "合并后时长或音轨校验失败"
            if cancelled and cancelled():
                return False, "已取消导出"
            if verify_frame:
                # Stream copy can succeed on encrypted payload. Decode one frame
                # before publishing, without passing any key to the child process.
                probe = run(["-v", "error", "-i", str(tmp_out), "-map", "0:v:0", "-frames:v", "1",
                             "-an", "-f", "framecrc", "-"], timeout=30)
                if probe.returncode or not re.search(r"^\s*0,", probe.stdout, re.M):
                    return False, "无法解码导出录像首帧，请核对码流密钥及录像编码"
                if cancelled and cancelled():
                    return False, "已取消导出"
            tmp_out.replace(output_path)
            if copied and all(name == "aac" for name in audio):
                return True, "已导出 MP4，直接保留 AAC 音轨"
            if audio:
                return True, "已导出 MP4，音轨已转为 AAC"
            return True, "已导出 MP4，源录像未检测到音轨"
        detail = (result.stderr or result.stdout).strip()
        return False, f"MP4 封装失败：{detail or result.returncode}"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"MP4 封装失败：{exc}"
    finally:
        if parts:
            manifest.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
