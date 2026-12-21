from __future__ import annotations

import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4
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


def _tools(exe, cancelled):
    base = [exe, "-y", "-nostdin", "-hide_banner"]

    def run(args: list[str], timeout: int | None = None) -> subprocess.CompletedProcess:
        cmd = [*base, *args]
        options = dict(text=True, encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if cancelled is None and timeout is not None:
            return subprocess.run(cmd, capture_output=True, timeout=timeout, **options)
        # Probes have a fixed deadline. Remux may run for hours on slow storage.
        output = Path(args[-1]) if timeout is None else None
        last_size = 0
        deadline = time.monotonic() + (timeout or 600)
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
            while True:
                now = time.monotonic()
                if output is not None:
                    try:
                        size = output.stat().st_size
                    except OSError:
                        size = 0
                    if size > last_size:
                        last_size = size
                        deadline = now + 600
                stopped = cancelled is not None and cancelled()
                if stopped or now >= deadline:
                    process.kill()
                    process.communicate()
                    return subprocess.CompletedProcess(cmd, process.returncode, "", "已取消导出" if stopped else "封装超时")
                try:
                    stdout, stderr = process.communicate(timeout=0.25)
                    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue

    def inspect(path: Path, *, timing=False):
        # The distribution includes ffmpeg but no separate ffprobe executable.
        # Only scan input headers. Ignore output mapping and container metadata.
        report = run(["-i", str(path)], timeout=30).stderr
        if timing:
            match = re.search(r"Input #0, mpeg,.*?Duration: [^,]+, start: (-?[\d.]+)", report, re.S)
            return float(match[1]) if match else None
        streams = re.findall(r"^\s*Stream #0:[^\n]*?: (Video|Audio): ([^\r\n]+)", report, re.M)
        audio = [text.split()[0] for kind, text in streams if kind == "Audio"]
        signature = []
        for kind, text in streams:
            # Bit rate can change between consecutive parts of the same camera.
            signature.append((kind, re.split(r", \d+ kb/s|, \d+(?:\.\d+)? fps", text)[0]))
        duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", report)
        seconds = (int(duration[1])*3600 + int(duration[2])*60 + float(duration[3])) if duration else None
        return signature, audio, seconds

    return run, inspect


def probe_segment(path, exe, cancelled):
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns), _tools(exe, cancelled)[1](path)


def _duplicate_packets(report, cancelled):
    """Match adjacent video packets by DTS, PTS, duration, size and payload digest."""
    previous = None
    duplicates = []
    count = 0
    scale = None
    with report.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("#tb 0:"):
                num, den = line.split(":")[1].split("/")
                scale = int(num) / int(den)
            if line.startswith("#"):
                continue
            if count % 4096 == 0 and cancelled and cancelled():
                raise ValueError("已取消导出")
            packet = tuple(field.strip() for field in line.split(","))
            if len(packet) < 6 or packet[0] != "0" or not scale:
                raise ValueError("无法校验视频包")
            if previous and int(packet[1]) <= int(previous[1]):
                if packet != previous or len(duplicates) >= 128:
                    raise ValueError("时间戳回退、同时间戳内容不同或重复过多，停止自动修复")
                duplicates.append((count, int(packet[1]) * scale))
            previous = packet
            count += 1
    return duplicates


def _volume_url(group):
    # Hikvision repeats its 40-byte IMKH header even inside an unfinished PES packet.
    with group[0].open("rb") as first:
        header = first.read(40)
        hik = header.startswith(b"IMKH") and first.read(4) == b"\x00\x00\x01\xba"
    urls = [str(group[0].absolute())]
    for path in group[1:]:
        url = str(path.absolute())
        if hik:
            with path.open("rb") as stream:
                if stream.read(40) != header:
                    raise ValueError("海康分卷文件头不一致，无法安全拼接")
            url = "subfile,,start,40,,:" + url
        urls.append(url)
    return "concat:" + "|".join(urls)


def _volume_sources(files, lengths, inspect):
    """Only join SDK volumes with continuous MPEG-PS clocks inside one download."""
    groups = []
    for path in files:
        if not groups or path.parent != groups[-1][-1].parent:
            groups.append([])
        groups[-1].append(path)
    sources = []
    for group in groups:
        if len(group) > 1:
            starts = [inspect(p, timing=True) for p in group]
            if all(t is not None for t in starts) and all(
                    abs(starts[i+1] - starts[i] - lengths[p]) <= 0.1
                    for i, p in enumerate(group[:-1])):
                sources.append(_volume_url(group))
                continue
        sources.extend(str(p.absolute()) for p in group)
    return sources


def remux_to_mp4(
    input_path: Path,
    output_path: Path,
    ffmpeg_exe: str | None = None,
    log_cb: Callable[[str], None] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
    parts: tuple[Path, ...] = (),
    verify_frame: bool = False,
    probes: dict | None = None,
    expected_seconds: float | None = None,
) -> tuple[bool, str]:
    """Copy video and retain every audio track in a compatible MP4."""
    exe = ffmpeg_exe or find_ffmpeg_executable()
    if not exe:
        return False, "未找到 FFmpeg，无法确认音轨"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".remux_{uuid4().hex}.mp4")
    report = tmp_out.with_suffix(".hash")
    manifest = tmp_out.with_suffix(".ffconcat")
    run, inspect_file = _tools(exe, cancelled)

    def inspect(path):
        if probes and path in probes:
            stat = path.stat()
            identity, result = probes[path]
            if identity == (stat.st_size, stat.st_mtime_ns) and result[0] and result[2]:
                return result
        return inspect_file(path)

    try:
        if cancelled and cancelled():
            return False, "已取消导出"
        signature, audio, duration = inspect(input_path)
        source = ["-xerror", "-i", str(input_path)]
        repaired = False
        if parts:
            if not duration or not any(kind == "Video" for kind, _ in signature):
                return False, "无法确认首段录像的时长或视频格式"
            lengths = {input_path: duration}
            for index, part in enumerate((input_path, *parts)):
                if cancelled and cancelled():
                    return False, "已取消导出"
                relative = part.relative_to(input_path.parent).as_posix()
                if not re.fullmatch(r"(?:part-\d+/)?recording(?:_\d+)?\.mp4", relative, re.I):
                    return False, "录像分片名称异常"
                if index:
                    other, _, seconds = inspect(part)
                    if other != signature or not seconds:
                        return False, "录像分片格式不一致或时长未知"
                    duration += seconds
                    lengths[part] = seconds
            sources = _volume_sources((input_path, *parts), lengths, inspect_file)
            if log_cb:
                log_cb(f"{len(parts)+1} 个文件，按 {len(sources)} 段读取，预计 {duration:.2f} 秒")
            if len(sources) == 1:
                source = ["-xerror", "-protocol_whitelist", "file,concat,subfile", "-i", sources[0]]
            else:
                lines = ["ffconcat version 1.0"]
                for name in sources:
                    if "\n" in name or "\r" in name:
                        raise ValueError("录像路径异常")
                    lines.append("file '" + name.replace("'", "'\\''") + "'")
                manifest.write_text("\n".join(lines) + "\n", encoding="utf8")
                source = ["-xerror", "-protocol_whitelist", "file,concat,subfile", "-f", "concat",
                          "-safe", "0", "-i", str(manifest)]

        if expected_seconds and (not duration or abs(duration - expected_seconds) > max(2, expected_seconds * .002)):
            return False, "分片总时长与请求时段不符，请检查下载是否完整"
        # Optional mapping covers silent recordings without a failed first encode.
        codec = ["-c:a", "aac"]
        for i, name in enumerate(audio):
            if name == "aac":
                codec.extend([f"-c:a:{i}", "copy"])
        if log_cb:
            log_cb("正在封装 MP4，保留视频及兼容的 AAC 音轨")
        args = ["-loglevel", "error", *source, "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy"]
        def encode(audio_codec):
            nonlocal repaired
            result = run([*args, *audio_codec, str(tmp_out)])
            if not result.returncode or "Non-monotonic DTS" not in result.stderr:
                return result
            if log_cb:
                log_cb("检测到 DTS 异常，正在核对视频包时间戳及内容")
            tmp_out.unlink(missing_ok=True)
            check = run(["-loglevel", "error", *source, "-map", "0:v:0", "-c:v", "copy",
                         "-f", "framehash", str(report)])
            if check.returncode:
                return check
            duplicates = _duplicate_packets(report, cancelled)
            if not duplicates:
                return result
            if log_cb:
                log_cb(f"确认 {len(duplicates)} 个重复视频包，位置（秒）" +
                       ", ".join(f"{pos:.3f}" for _, pos in duplicates))
            drop = "+".join(f"eq(n,{index})" for index, _ in duplicates)
            repaired = True
            return run([*args, "-bsf:v", f"noise=drop='{drop}'", *audio_codec, str(tmp_out)])

        result = encode(codec)
        copied = "copy" in codec
        if result.returncode and result.stderr != "封装超时" and copied and not (cancelled and cancelled()):
            tmp_out.unlink(missing_ok=True)
            result = encode(["-c:a", "aac"])
            copied = False
        if result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            if parts or repaired or expected_seconds:
                output, tracks, length = inspect(tmp_out)
                if (not any(k == "Video" for k, _ in output) or len(tracks) != len(audio) or not length or not duration
                        or abs(length - duration) > max(1, duration * 0.002)):
                    return False, "合并后时长或音轨校验失败"
                boundary = 0
                for part in (input_path, *parts[:-1]) if parts else ():
                    boundary += lengths[part]
                    probe = run(["-v", "error", "-xerror", "-ss", str(max(0, boundary - 1)),
                                 "-i", str(tmp_out), "-t", "2", "-map", "0:v:0", "-f", "framecrc", "-"],
                                timeout=60)
                    if probe.returncode or not re.search(r"^\s*0,", probe.stdout, re.M):
                        return False, f"分片交界处 {boundary:.2f} 秒解码校验失败"
                if log_cb:
                    log_cb(f"封装校验通过，时长 {length:.2f} 秒，音轨 {len(tracks)} 路")
            if cancelled and cancelled():
                return False, "已取消导出"
            if verify_frame or repaired:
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
        report.unlink(missing_ok=True)
        if parts:
            manifest.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
