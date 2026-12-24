from __future__ import annotations

from contextlib import ExitStack
import re
import shutil
import subprocess
import sys
import time
from threading import Thread
from statistics import median
from uuid import uuid4
from pathlib import Path
from typing import Callable

from app.diagnostics import enabled, trace
from app.media_timing import duration_matches, track_lengths, timeline_error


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


class _Capture:
    """Drain a subprocess pipe continuously, keeping headers and the error tail."""
    LIMIT = 65536
    MARKERS = (b"non-monotonic", b"invalid", b"no space left")

    def __init__(self, pipe):
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0
        self.counts = dict.fromkeys(self.MARKERS, 0)
        self.thread = Thread(target=self._read, args=(pipe,), daemon=True)
        self.thread.start()

    def _read(self, pipe):
        overlap = b""
        while block := pipe.read(32768):
            self.total += len(block)
            text = overlap + block.lower()
            for marker in self.MARKERS:
                self.counts[marker] += text.count(marker) - overlap.count(marker)
            overlap = text[-16:]
            take = min(len(block), self.LIMIT - len(self.head))
            self.head.extend(block[:take])
            self.tail.extend(block[take:])
            del self.tail[:-self.LIMIT]

    def result(self):
        self.thread.join()
        gap = b"\n...[truncated]...\n" if self.total > 2 * self.LIMIT else b""
        return (self.head + gap + self.tail).decode("utf8", "replace").replace("\r\n", "\n")


def _tools(exe, cancelled, notify=None, task=""):
    base = [exe, "-y", "-nostdin", "-hide_banner"]

    def run(args: list[str], timeout: int | None = None, *, duration=None) -> subprocess.CompletedProcess:
        cmd = [*base, *args]
        options = dict(creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Probes have a fixed deadline. Remux may run for hours on slow storage.
        output = Path(args[-1]) if timeout is None else None
        last_size = 0
        deadline = time.monotonic() + (timeout or 600)
        with ExitStack() as stack:
            monitor = output is not None and notify is not None
            if monitor:
                stats = output.with_suffix(".progress")
                stack.callback(stats.unlink, missing_ok=True)
                cmd[1:1] = ["-nostats", "-progress", str(stats)]
                position = offset = 0
                buffer = ""
                speed = 0.0
                began = time.monotonic()
                last_ui = last_log = began - 10
                phase = "核对视频包" if output.suffix == ".hash" else "封装 MP4"
            process = stack.enter_context(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options))
            out, err = _Capture(process.stdout), _Capture(process.stderr)
            def finish():
                if process.poll() is None:
                    process.kill()
                process.wait()
                out.thread.join()
                err.thread.join()
            stack.callback(finish)
            if monitor:
                trace("FFmpeg启动", task=task, pid=process.pid, phase=phase)
            while True:
                now = time.monotonic()
                if monitor:
                    try:
                        with stats.open("rb") as file:
                            file.seek(offset)
                            buffer += file.read(65536).decode("ascii", "ignore")
                            offset = file.tell()
                    except OSError:
                        pass
                    *rows, buffer = buffer.split("\n")
                    buffer = buffer[-1024:]
                    for row in rows:
                        key, _, value = row.strip().partition("=")
                        if key == "out_time_us" and len(value) <= 20 and value.isdigit() and int(value) > position:
                            position = int(value)
                            deadline = now + 600
                        elif key == "speed":
                            try:
                                speed = float(value.rstrip("x"))
                            except ValueError:
                                speed = 0

                if output is not None:
                    try:
                        size = output.stat().st_size
                    except OSError:
                        size = 0
                    if size > last_size:
                        last_size = size
                        deadline = now + 600
                if monitor and now - last_ui >= 1:
                    last_ui = now
                    idle = int(max(0, now + 600 - deadline))
                    seconds = position / 1e6
                    msg = f"{phase} · 已处理 {seconds:.1f} 秒 · {last_size / 1048576:.1f} MiB"
                    if 0 < speed < 1e9:
                        msg += f" · {speed:.1f}x"
                        if duration and duration > seconds:
                            msg += f" · 预计剩余 {int((duration-seconds)/speed)} 秒"
                    if idle >= 60:
                        msg += f" · {'可能停滞' if idle >= 180 else '进度异常'} {idle} 秒"
                    notify(min(97, 88 + int(10 * seconds / duration)) if duration else 88, msg)
                    if enabled() and now - last_log >= 10:
                        last_log = now
                        try:
                            free = shutil.disk_usage(output.parent).free
                        except OSError:
                            free = None
                        trace("FFmpeg运行", task=task, pid=process.pid, phase=phase, seconds=seconds,
                              speed=speed, size=last_size, free=free, idle=idle, elapsed=int(now-began))
                stopped = cancelled is not None and cancelled()
                if stopped or now >= deadline:
                    trace("FFmpeg终止", task=task, cancelled=stopped, timeout=not stopped, size=last_size)
                    process.kill()
                    process.wait()
                    return subprocess.CompletedProcess(cmd, process.returncode, "", "已取消导出" if stopped else "封装超时")
                try:
                    process.wait(timeout=0.25)
                    stdout, stderr = out.result(), err.result()
                    if monitor:
                        trace("FFmpeg退出", task=task, code=process.returncode,
                              dts=err.counts[b"non-monotonic"], invalid=err.counts[b"invalid"],
                              disk_full=bool(err.counts[b"no space left"]), stderr_bytes=err.total,
                              size=output.stat().st_size if output.exists() else 0)
                    result = subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                    result.non_monotonic = bool(err.counts[b"non-monotonic"])
                    return result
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
        if enabled() and task:
            trace("媒体探测", task=task, role="输出" if path.name.startswith(".remux_") else "源文件",
                  demuxer=re.findall(r"^Input #0, ([\w,]+), from ", report, re.M)[:1],
                  timing=re.findall(r"(?:start: -?[0-9.]+|[0-9.]+[kM]? (?:fps|tbr|tbn)|[0-9]{2,5}x[0-9]{2,5})", report)[:24])
        audio = [text.split()[0] for kind, text in streams if kind == "Audio"]
        signature = []
        for kind, text in streams:
            # Bit rate can change between consecutive parts of the same camera.
            signature.append((kind, re.split(r", \d+ kb/s|, \d+(?:\.\d+)? fps", text)[0]))
        duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", report)
        seconds = (int(duration[1])*3600 + int(duration[2])*60 + float(duration[3])) if duration else None
        return signature, audio, seconds

    return run, inspect


def _sample_packets(run, path, task, role, cancelled):
    # Bounded stream-copy probes. Only numeric timestamps are retained, never packet data.
    first = None
    for location, seek in (("开头", []), ("尾部", ["-sseof", "-2"])):
        if cancelled and cancelled():
            return
        try:
            probe = run(["-v", "error", *seek, "-copyts", "-i", str(path), "-map", "0:v:0",
                         "-c:v", "copy", "-frames:v", "32", "-f", "framecrc", "-"], timeout=10)
        except (OSError, subprocess.SubprocessError):
            trace("时间戳抽样失败", task=task, role=role, location=location)
            continue
        rows = re.findall(r"^0,\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),", probe.stdout, re.M)
        scale = re.search(r"#tb 0: (\d+/\d+)", probe.stdout)
        if seek and rows and rows == first:
            trace("尾部定位未确认", task=task, role=role, reason="时间戳与开头相同")
        first = rows
        trace("视频包抽样", task=task, role=role, location=location, code=probe.returncode,
              time_base=scale[1] if scale else None, dts_pts_duration=rows)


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


def _identical_files(left, right, cancelled):
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as a, right.open("rb") as b:
        while chunk := a.read(1024 * 1024):
            if cancelled and cancelled():
                raise ValueError("已取消导出")
            if chunk != b.read(len(chunk)):
                return False
    return True


def _check_slices(lengths, expected, cancelled, invalid_slice=None):
    # A recorder can split one time request into several native volumes.
    groups = {}
    for path, seconds in lengths.items():
        groups.setdefault(path.parent, []).append((path, seconds))
    if len(groups) != len(expected):
        raise ValueError("实际下载时段数量与录像索引不符")
    previous = None
    for i, (group, seconds) in enumerate(zip(groups.values(), expected), 1):
        total = sum(length for _, length in group)
        if not duration_matches(total, seconds):
            if invalid_slice:
                invalid_slice(i-1)
            raise ValueError(f"第 {i} 段预计有效录像 {seconds:.1f} 秒，实际 {total:.1f} 秒，可能缺失或重叠")
        if previous and len(group) == len(previous) and all(
                _identical_files(left, right, cancelled) for (left, _), (right, _) in zip(previous, group)):
            if invalid_slice:
                invalid_slice(i-2)
                invalid_slice(i-1)
            raise ValueError(f"第 {i-1}、{i} 段内容完全重复，无法确认录像连续性")
        previous = group


def _check_samples(run, path, length, task, cancelled):
    rates = []
    for offset in sorted({0, length / 2, max(0, length - 2)} if length >= 4 else {0}):
        if cancelled and cancelled():
            raise ValueError("已取消导出")
        result = run(["-v", "error", "-xerror", "-ss", str(offset), "-i", str(path),
                      "-map", "0:v:0", "-frames:v", "16", "-an", "-fps_mode", "passthrough",
                      "-enc_time_base", "1:1000000", "-vf", "scale=64:-2", "-f", "framecrc", "-"],
                     timeout=30)
        pts = [int(x) for x in re.findall(r"^0,\s*-?\d+,\s*(-?\d+),", result.stdout, re.M)]
        if result.returncode or not pts:
            raise ValueError(f"录像 {offset:.1f} 秒处解码失败，请检查录像数据、码流密钥及编码")
        steps = [b-a for a, b in zip(pts, pts[1:])]
        if any(step <= 0 for step in steps):
            raise ValueError(f"录像 {offset:.1f} 秒处的画面时间戳未递增")
        if len(steps) >= 5:
            fps = 1_000_000 / median(steps)
            rates.append(fps)
            trace("视频帧间隔抽样", task=task, position=offset, fps=round(fps, 2))
    # Avoid treating a low or variable frame rate alone as corrupted video.
    if rates and (median(rates) > 240 or (max(rates) > 120 and max(rates) > 4 * min(rates))):
        raise ValueError(f"视频时间戳异常，抽样帧率最高 {max(rates):.1f} fps，可能出现快进")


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
    requested_seconds: float | None = None,
    slice_seconds: tuple = (),
    invalid_slice=None,
    progress=None, task="", dahua_seconds=None,
) -> tuple[bool, str]:
    """Copy video and retain every audio track in a compatible MP4."""
    exe = ffmpeg_exe or find_ffmpeg_executable()
    if not exe:
        return False, "未找到 FFmpeg，无法确认音轨"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".remux_{uuid4().hex}.mp4")
    report = tmp_out.with_suffix(".hash")
    manifest = tmp_out.with_suffix(".ffconcat")
    run, inspect_file = _tools(exe, cancelled, progress, task)
    if progress:
        progress(86, "正在分析录像格式和分片…")

    def inspect(path):
        if probes and path in probes:
            stat = path.stat()
            identity, result = probes[path]
            if identity == (stat.st_size, stat.st_mtime_ns) and result[0] and result[2]:
                return result
        return inspect_file(path)

    try:
        requested = requested_seconds or dahua_seconds or expected_seconds
        expected = expected_seconds or requested
        gap = ""
        if cancelled and cancelled():
            return False, "已取消导出"
        signature, audio, duration = inspect(input_path)
        if dahua_seconds is not None and enabled():
            _sample_packets(run, input_path, task, "源文件", cancelled)
            if parts:
                _sample_packets(run, parts[-1], task, "末分片", cancelled)
        source = ["-xerror", "-i", str(input_path)]
        timing = []
        if dahua_seconds is not None and not parts:
            from .dahua_timing import continuous_dhav
            profile = continuous_dhav(input_path, cancelled)
            if profile:
                offset, duration, has_audio = profile
                if audio and not has_audio:
                    raise ValueError("大华录像音轨与数据包不一致，停止自动修复")
                audio = ["pcm_alaw"] if has_audio else []
                source = ["-xerror", "-skip_initial_bytes", str(offset), "-f", "dhav", "-i", str(input_path)]
                timing = ["-video_track_timescale", "1000", "-bsf:v",
                          "setts=pts=N*40:dts=N*40:duration=40"]
                if has_audio:
                    timing.extend(["-af", "asetpts=N/SR/TB"])
                if log_cb:
                    log_cb(f"大华 DHAV 数据包序号连续，跳过前缀 {offset} 字节，按 25 fps 重建时间轴，时长 {duration:.2f} 秒")
        repaired = False
        if parts:
            if not duration or not any(kind == "Video" for kind, _ in signature):
                if invalid_slice and not (cancelled and cancelled()):
                    invalid_slice(0)
                return False, "无法确认首段录像的时长或视频格式"
            lengths = {input_path: duration}
            for index, part in enumerate((input_path, *parts)):
                if progress:
                    progress(86 + index * 2 // (len(parts)+1), f"分析分片 {index+1}/{len(parts)+1}")
                trace("分析分片", task=task, index=index+1, total=len(parts)+1)
                if cancelled and cancelled():
                    return False, "已取消导出"
                relative = part.relative_to(input_path.parent).as_posix()
                if not re.fullmatch(r"(?:part-\d+/)?recording(?:_\d+)?\.mp4", relative, re.I):
                    return False, "录像分片名称异常"
                if index:
                    other, _, seconds = inspect(part)
                    if other != signature or not seconds:
                        if invalid_slice and not (cancelled and cancelled()):
                            invalid_slice(int(part.parent.name[5:]) if part.parent != input_path.parent else 0)
                        return False, "录像分片格式不一致或时长未知"
                    duration += seconds
                    lengths[part] = seconds
            if slice_seconds:
                _check_slices(lengths, slice_seconds, cancelled, invalid_slice)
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

        if enabled():
            codecs = [(kind, token) for kind, text in signature for token in text.split()[:1]
                      if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", token)]
            trace("源录像", task=task, seconds=duration, parts=len(parts)+1, requested=dahua_seconds, codecs=codecs)
        if not parts and len(slice_seconds) > 1:
            return False, "缺少下载时段，未生成 MP4"
        if expected and duration and not duration_matches(duration, expected):
            return False, f"预计有效录像 {expected:.1f} 秒，源录像 {duration:.1f} 秒，请检查下载是否完整"
        # Optional mapping covers silent recordings without a failed first encode.
        codec = ["-c:a", "aac"]
        for i, name in enumerate(audio):
            if name == "aac":
                codec.extend([f"-c:a:{i}", "copy"])
        if log_cb:
            log_cb("正在封装 MP4，保留视频及兼容的 AAC 音轨")
        args = ["-loglevel", "warning" if enabled() else "error", *source, "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy"]
        def encode(audio_codec):
            nonlocal repaired
            result = run([*args, *timing, *audio_codec, str(tmp_out)], duration=duration)
            if timing:
                return result
            if not result.returncode or not getattr(result, "non_monotonic", "non-monotonic" in result.stderr.lower()):
                return result
            if log_cb:
                log_cb("检测到 DTS 异常，正在核对视频包时间戳及内容")
            tmp_out.unlink(missing_ok=True)
            check = run(["-loglevel", "error", *source, "-map", "0:v:0", "-c:v", "copy",
                         "-f", "framehash", str(report)])
            if check.returncode:
                if (dahua_seconds is not None and "non-monotonic" in check.stderr.lower()
                        and not (cancelled and cancelled())):
                    raise ValueError("大华录像时间戳回退，无法确认帧顺序，已停止自动封装。请保留 RAW 文件用于分析。")
                return check
            try:
                duplicates = _duplicate_packets(report, cancelled)
            except ValueError as exc:
                trace("视频包核对失败", task=task, reason=str(exc)[:100])
                raise
            trace("视频包核对完成", task=task, duplicates=len(duplicates))
            if not duplicates:
                if audio:
                    # The DTS error may belong to an AAC packet at the cut.
                    # Let the normal audio transcode fallback run.
                    return result
                raise ValueError("视频时间戳异常，未找到可安全移除的重复包")
            if log_cb:
                log_cb(f"确认 {len(duplicates)} 个重复视频包，位置（秒）" +
                       ", ".join(f"{pos:.3f}" for _, pos in duplicates))
            drop = "+".join(f"eq(n,{index})" for index, _ in duplicates)
            repaired = True
            return run([*args, "-bsf:v", f"noise=drop='{drop}'", *audio_codec, str(tmp_out)], duration=duration)

        result = encode(codec)
        copied = "copy" in codec
        if result.returncode and result.stderr != "封装超时" and copied and not (cancelled and cancelled()):
            tmp_out.unlink(missing_ok=True)
            result = encode(["-c:a", "aac"])
            copied = False
        if result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            if progress:
                progress(98, "正在校验 MP4 时长及音轨…")
            if parts or repaired or expected or verify_frame:
                output, tracks, length = inspect(tmp_out)
                if dahua_seconds is not None and enabled():
                    _sample_packets(run, tmp_out, task, "输出", cancelled)
                media = track_lengths(tmp_out)
                error = timeline_error(requested, duration, length, media, covered=expected)
                trace("时间轴校验", task=task, requested=requested, expected=expected, source=duration,
                      container=length, tracks=media, error=error)
                if error:
                    return False, error
                if (not any(k == "Video" for k, _ in output) or len(tracks) != len(audio)
                        or len(media.get("soun", ())) != len(audio)):
                    return False, "封装后视频或音轨数量校验失败"
                if requested and expected < requested:
                    gap = f"存在录像空档，请求 {requested:.1f} 秒，实际录像 {length:.1f} 秒。"
                _check_samples(run, tmp_out, length, task, cancelled)
                boundary = 0
                for i, part in enumerate((input_path, *parts[:-1]) if parts else ()):
                    if progress:
                        progress(98, f"校验分片交界 {i+1}/{len(parts)}")
                    trace("校验分片交界", task=task, index=i+1, count=len(parts))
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
            if progress:
                progress(99, "校验通过，正在保存…")
            tmp_out.replace(output_path)
            if copied and all(name == "aac" for name in audio):
                return True, gap + "已导出 MP4，直接保留 AAC 音轨"
            if audio:
                return True, gap + "已导出 MP4，音轨已转为 AAC"
            return True, gap + "已导出 MP4，源录像未检测到音轨"
        detail = (result.stderr or result.stdout).strip()
        return False, f"MP4 封装失败：{detail[-1024:] or result.returncode}"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"MP4 封装失败：{exc}"
    finally:
        report.unlink(missing_ok=True)
        if parts:
            manifest.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
