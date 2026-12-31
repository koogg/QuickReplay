from __future__ import annotations

from contextlib import ExitStack, nullcontext
from itertools import groupby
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


class _PacketScan:
    """Consume framehash as it arrives, without storing a report per frame."""
    def __init__(self, pipe, cancelled):
        self.error = self.plan = None
        self.total = 0
        self.thread = Thread(target=self._read, args=(pipe, cancelled), daemon=True)
        self.thread.start()

    def _read(self, pipe, cancelled):
        def rows():
            for line in pipe:
                self.total += len(line)
                yield line.decode("ascii")
        try:
            self.plan = _packet_plan(rows(), cancelled)
        except Exception as exc:
            self.error = exc
            # Continue draining so FFmpeg cannot block on a full pipe.
            while pipe.read(65536):
                pass

    def result(self):
        self.thread.join()
        if self.error:
            raise self.error
        return ""


def _tools(exe, cancelled, notify=None, task=""):
    base = [exe, "-y", "-nostdin", "-hide_banner"]

    def run(args: list[str], timeout: int | None = None, *, duration=None, scan=None) -> subprocess.CompletedProcess:
        cmd = [*base, *args]
        options = dict(creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # Probes have a fixed deadline. Remux may run for hours on slow storage.
        output = scan or (Path(args[-1]) if timeout is None else None)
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
            err = _Capture(process.stderr)
            out = _PacketScan(process.stdout, cancelled) if scan else _Capture(process.stdout)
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

                if scan:
                    if out.error:
                        raise out.error
                    if out.total > last_size:
                        last_size = out.total
                        deadline = now + 600
                elif output is not None:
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
                              size=out.total if scan else output.stat().st_size if output.exists() else 0)
                    result = subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
                    if scan:
                        result.plan = out.plan
                    result.non_monotonic = bool(err.counts[b"non-monotonic"])
                    return result
                except subprocess.TimeoutExpired:
                    continue

    # One tools instance belongs to one export. Reuse start times already
    # read while inspecting the same source and demuxer.
    starts = {}
    def inspect(path: Path, *, timing=False, mpeg=False):
        # The distribution includes ffmpeg but no separate ffprobe executable.
        # Only scan input headers. Ignore output mapping and container metadata.
        opts = ["-protocol_whitelist", "file,concat,subfile", "-f", "mpeg",
                "-analyzeduration", "20000000", "-probesize", "16777216"] if mpeg else []
        if timing and (path, mpeg) in starts:
            return starts[path, mpeg]
        report = run([*opts, "-i", str(path)], timeout=30).stderr
        match = re.search(r"Input #0, mpeg,.*?Duration: [^,]+, start: (-?[\d.]+)", report, re.S)
        starts[path, mpeg] = float(match[1]) if match else None
        if timing:
            return starts[path, mpeg]
        streams = re.findall(r"^\s*Stream #0:[^\n]*?: (Video|Audio): ([^\r\n]+)", report, re.M)
        if enabled() and task:
            trace("媒体探测", task=task, role="输出" if isinstance(path, Path) and path.name.startswith(".remux_") else "源文件",
                  aligned=mpeg, tracks=[(kind, text.split()[0].rstrip(",")) for kind, text in streams
                                        if re.fullmatch(r"[a-zA-Z0-9_]{1,32},?", text.split()[0])],
                  demuxer=re.findall(r"^Input #0, ([\w,]+), from ", report, re.M)[:1],
                  timing=re.findall(r"(?:start: -?[0-9.]+|[0-9.]+[kM]? (?:fps|tbr|tbn|Hz)|[0-9]{2,5}x[0-9]{2,5})", report)[:24])
        audio = [text.split()[0].rstrip(",") for kind, text in streams if kind == "Audio"]
        signature = []
        for kind, text in streams:
            # Bit rate can change between consecutive parts of the same camera.
            signature.append((kind, re.split(r", (?:start: |[0-9.]+[kM]? (?:kb/s|fps|tbr|tbn)\b)", text)[0]))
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
    return _packet_plan(report, cancelled)[0]


def _packet_plan(report, cancelled, *, dhav_seconds=None, task=""):
    """Separate byte-identical repeats from isolated DHAV timestamp collisions."""
    ties = 0
    first = None
    max_gap = 0
    tied = False
    simple = True
    h264 = False
    previous = None
    duplicates = []
    count = 0
    scale = None
    with (report.open(encoding="ascii") if isinstance(report, Path) else nullcontext(report)) as stream:
        for line in stream:
            if line.strip() == "#codec_id 0: h264":
                h264 = True
            if line.startswith("#tb 0:"):
                num, den = line.split(":")[1].split("/")
                if int(den) <= 0 or int(num) <= 0:
                    raise ValueError("无效的视频包时间基")
                scale = int(num) / int(den)
            if line.startswith("#"):
                continue
            if count % 4096 == 0 and cancelled and cancelled():
                raise ValueError("已取消导出")
            packet = tuple(field.strip() for field in line.split(","))
            if len(packet) < 6 or packet[0] != "0" or not scale:
                raise ValueError("无法校验视频包")
            dts = int(packet[1])
            if first is None:
                first = dts
            if dhav_seconds:
                simple &= (packet[1] == packet[2] and int(packet[4]) > 0
                           and re.fullmatch(r"[0-9a-f]{64}", packet[5]) is not None)
            if previous:
                step = dts - int(previous[1])
                max_gap = max(max_gap, step)
                if step < 0 or (tied and step < 2):
                    raise ValueError(f"视频时间戳回退或连续冲突，第 {count+1} 包，间隔 {step*scale:.6f} 秒")
                tied = False
                if step == 0:
                    if packet == previous:
                        if len(duplicates) >= 128:
                            raise ValueError("视频时间戳重复包超过 128 个，停止自动修复")
                        duplicates.append((count, dts * scale))
                    elif dhav_seconds and packet[5] != previous[5]:
                        ties += 1
                        tied = True
                        if ties <= 5:
                            trace("大华同时间戳不同帧", task=task, packet=count+1, seconds=dts*scale)
                    else:
                        raise ValueError(f"视频时间戳相同但内容不同，第 {count+1} 包，停止自动修复")
            previous = packet
            count += 1
    if ties:
        span = (int(previous[1]) - first) * scale
        trace("大华时间戳核对", task=task, packets=count, collisions=ties, duplicates=len(duplicates),
              span=span, max_gap=max_gap*scale, expected=dhav_seconds)
        if (not simple or not h264 or scale != 0.001 or duplicates or count < 25
                or ties * 10 > count or max_gap > 1000
                or abs(span - dhav_seconds) > 2 or abs(count / 25 - dhav_seconds) > 2):
            raise ValueError("大华视频时间戳冲突，帧数、时间跨度或包顺序无法确认，停止自动修复")
    return duplicates, ties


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
                    raise ValueError(f"{path.name} 海康分卷文件头不一致，无法安全拼接")
            url = "subfile,,start,40,,:" + url
        urls.append(url)
    return "concat:" + "|".join(urls)


_VIDEO_PES = re.compile(rb"\x00\x00\x01[\xe0-\xef]..(?:[\x20-\x3f]|[\x80-\xbf][\x80-\xff]..)", re.S)
_RESOLUTION = re.compile(r"\b[1-9]\d+x[1-9]\d+\b")  # Ignore codec tags such as 0x24.
_SAMPLE_RATE = re.compile(r"\b[1-9]\d+ Hz\b")


def _hik_probe_url(path, prefix=40, *, keep_header=False):
    # The cut can be mid-packet. For probing only, start on a video PES with
    # timestamps. The actual remux retains every byte after the IMKH header.
    with path.open("rb") as stream:
        stream.seek(prefix)
        block = stream.read(2 * 1024 * 1024)
    match = _VIDEO_PES.search(block)
    offset = prefix + match.start() if match else prefix
    aligned = f"subfile,,start,{offset},,:{path.absolute()}"
    if keep_header and prefix:
        # FFmpeg uses IMKH to identify Hikvision G.711 A-law. Without it
        # the same audio PES can be mistaken for MP2 with zero channels.
        return f"concat:subfile,,end,{prefix},,:{path.absolute()}|{aligned}"
    return aligned


def _clock_delta(start, end):
    # MPEG PTS wraps after about 26.5 hours.
    return (end - start) % (2**33 / 90000)


def _video_edge(path, prefix, *, end):
    """Read the nearest video PTS at a PS split, independent of interleaved audio."""
    limit = 2 * 1024 * 1024
    with path.open("rb") as stream:
        stream.seek(max(prefix, path.stat().st_size - limit) if end else prefix)
        data = stream.read(limit)
    edge = None
    for match in _VIDEO_PES.finditer(data):
        pos = match.start()
        offset = pos + (6 if data[pos + 6] < 0x40 else 9)
        pts = data[offset:offset + 5]
        if (len(pts) != 5 or pts[0] >> 4 not in (2, 3)
                or not (pts[0] & pts[2] & pts[4] & 1)):
            continue
        ticks = ((pts[0] & 14) << 29 | pts[1] << 22 | (pts[2] & 254) << 14
                 | pts[3] << 7 | pts[4] >> 1)
        edge = data[pos + 3], ticks / 90000
        if not end:
            break
    return edge


def _format_conflict(reference, current, *, incomplete):
    # An incomplete probe may omit the profile or use a different decoder
    # name. Reject confirmed format changes even if a later probe would match.
    for kind, text in current:
        # When demuxing starts inside a PS packet, FFmpeg can guess G.711
        # (even 8000 Hz) without identifying video or a single timestamp.
        # Only the aligned probe may confirm audio in that case.
        if incomplete and kind == "Audio":
            continue
        pattern = _RESOLUTION if kind == "Video" else _SAMPLE_RATE
        size = pattern.search(text)
        if size:
            codec = text.split()[0].rstrip(",")
            if not any(k == kind and desc.split()[0].rstrip(",") == codec
                       and size.group() in pattern.findall(desc) for k, desc in reference):
                return True
    return False


def _volume_issue(reference, current, seconds, *, aligned=False):
    if not current:
        return "未识别到音视频流"
    if current != reference:
        for kind, name in (("Video", "视频"), ("Audio", "音频")):
            before = [text for k, text in reference if k == kind]
            after = [text for k, text in current if k == kind]
            if len(before) != len(after):
                return f"{name}轨道数不一致（首卷 {len(before)}，本卷 {len(after)}）"
            if before != after:
                return f"{name}格式不一致"
        # An aligned cut may swap discovery order between audio and video.
        # The comparisons above still enforce exact order within each kind.
        if not aligned or len(current) != len(reference):
            return "音视频流顺序不一致"
    if not seconds:
        return "时长未知"
    return ""


def _hik_video_tail(part, retry, signature):
    """A tiny PS tail may lack an SPS or be misidentified as undecodable MP3."""
    if len(signature) != 1 or signature[0][0] != "Video" or len(retry) != 1:
        return False
    kind, text = retry[0]
    if kind == "Video":
        return (text.split(",")[0] in ("none", signature[0][1].split()[0])
                and not re.search(r"\d+x\d+", text))
    if kind != "Audio" or not re.match(r"mp3\b.*?, 0 channels\b", text):
        return False

    # Do not simply ignore audio. Require a complete chain of packets from
    # the first byte after IMKH, with one video stream and no audio/private PES.
    with part.open("rb") as stream:
        stream.seek(40)
        data = stream.read(1024 * 1024)
    offset = 0
    video_id = None
    while offset < len(data):
        if offset + 6 > len(data) or not data.startswith(b"\x00\x00\x01", offset):
            return False
        code = data[offset + 3]
        if code == 0xba and data[offset + 4] >> 4 == 2:  # MPEG-1 pack header
            offset += 12
            continue
        size = int.from_bytes(data[offset + 4:offset + 6], "big")
        if not size:
            return False
        if 0xe0 <= code <= 0xef:
            if video_id is not None and video_id != code:
                return False
            video_id = code
        elif code != 0xbe:  # padding
            return False
        offset += 6 + size
    return offset == len(data) and video_id is not None


def _volume_sources(group, probes, signature, inspect, cancelled, log_cb, task):
    """Validate one download window. Never join native bytes across windows."""
    first = group[0]
    with first.open("rb") as stream:
        header = stream.read(44)
    prefix = 40 if header.startswith(b"IMKH") else 0
    ps = len(group) > 1 and header[prefix:prefix+4] == b"\0\0\1\xba"
    keep_header = bool(prefix) and any(
        kind == "Audio" and text.split()[0].rstrip(",") == "pcm_alaw" for kind, text in signature)
    lengths, starts = {}, []
    recovered = False
    for i, part in enumerate(group):
        if cancelled and cancelled():
            raise ValueError("已取消导出")
        other, _, seconds = probes[part]
        label = f"{part.name}（卷 {i+1}/{len(group)}，{part.stat().st_size} 字节）"
        start = inspect(part, timing=True) if len(group) > 1 else None
        needs_probe = not seconds or other != signature or start is None
        incomplete = not seconds and start is None and not any(
            kind == "Video" and _RESOLUTION.search(text) for kind, text in other)
        conflict = _format_conflict(signature, other, incomplete=incomplete) if i and needs_probe else False
        if i and needs_probe:
            trace("分卷复探判定", task=task, volume=i+1, ps=ps, prefix=prefix,
                  incomplete=incomplete, conflict=conflict, start=start, seconds=seconds)
        if ps and i and not conflict and needs_probe:
            url = _hik_probe_url(part, prefix, keep_header=keep_header)
            retry, _, duration = inspect(url, mpeg=True)
            stamp = inspect(url, timing=True, mpeg=True)
            reason = _volume_issue(signature, retry, duration, aligned=True) or (
                "起始时间未知" if stamp is None else "")
            if (reason and prefix and i == len(group)-1 and part.stat().st_size <= 1024*1024 and stamp is not None
                  and _hik_video_tail(part, retry, signature)
                  and not any(re.search(r"\d+x\d+|\d+ Hz", text) for _, text in other)):
                # A short last volume may contain no SPS. Derive its end from
                # the preceding volume plus the tail, not the requested time.
                prev = group[i-1]
                pair = f"concat:{_hik_probe_url(prev)}|subfile,,start,40,,:{part.absolute()}"
                joined, _, span = inspect(pair, mpeg=True)
                anchor = inspect(pair, timing=True, mpeg=True)
                if joined == signature and span and anchor is not None:
                    tail = span - _clock_delta(anchor, stamp)
                    if 0 < tail <= 2:
                        duration, reason = tail, ""
            other, seconds, start = retry, duration, stamp
            if not reason:
                recovered = True
            trace("海康分卷复探", task=task, volume=i+1, start=stamp, seconds=duration,
                  keep_imkh=keep_header, reason=reason)
        else:
            reason = _volume_issue(signature, other, seconds)
        if reason:
            detail = f"{label} {reason}，时长 {seconds}，实际 {other}，首卷 {signature}"
            if log_cb:
                log_cb(detail)
            trace("分卷校验失败", task=task, volume=i+1, reason=reason, seconds=seconds,
                  size=part.stat().st_size, tracks=len(other), expected_tracks=len(signature))
            raise ValueError(f"{label} {reason}")
        lengths[part] = seconds
        starts.append(start)
    if len(group) > 1:
        for i, (left, right) in enumerate(zip(starts, starts[1:])):
            delta = None if left is None or right is None else _clock_delta(left, right)
            if delta is not None and abs(delta - lengths[group[i]]) <= 0.1:
                continue
            # In PS the container start can be an earlier audio PTS. Only
            # correct a small skew when the actual video packets are contiguous.
            if (ps and recovered and delta is not None and delta > 0
                    and abs(delta - lengths[group[i]]) <= 2):
                last = _video_edge(group[i], prefix, end=True)
                first_pts = _video_edge(group[i+1], prefix, end=False)
                if last and first_pts and last[0] == first_pts[0]:
                    gap = _clock_delta(last[1], first_pts[1])
                    trace("分卷视频交界", task=task, volume=i+1, gap=gap, delta=delta)
                    if 0 < gap <= 0.1:
                        lengths[group[i]] = delta
                        continue
            trace("分卷交界未确认", task=task, previous=group[i].name, current=group[i+1].name,
                  start=left, next_start=right, delta=delta, duration=lengths[group[i]])
            if recovered:
                raise ValueError(f"{group[i].name} 与 {group[i+1].name} 时间戳连续性未确认"
                                 f"（起点 {left}、{right} 秒，前卷时长 {lengths[group[i]]} 秒）")
            break
        else:
            source = _volume_url(group)
            if recovered and log_cb:
                log_cb(f"海康 {len(group)} 卷复探通过，按连续录像读取")
            return [source], lengths
    return [str(p.absolute()) for p in group], lengths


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
        # Short decode probes do not benefit from a full frame-thread pool.
        # Keep the remux and full verification paths unchanged.
        result = run(["-v", "error", "-xerror", "-ss", str(offset), "-threads:v", "2", "-i", str(path),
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


_HIK_SCAN_SECONDS = 3600


def _drop_duplicates(duplicates, log_cb):
    if log_cb:
        log_cb(f"确认 {len(duplicates)} 个重复视频包，位置（秒）" +
               ", ".join(f"{pos:.3f}" for _, pos in duplicates))
    drop = "+".join(f"eq(n,{index})" for index, _ in duplicates)
    return ["-bsf:v", f"noise=drop='{drop}'"]


def remux_to_mp4(
    input_path: Path,
    output_path: Path,
    ffmpeg_exe: str | None = None,
    log_cb: Callable[[str], None] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
    parts: tuple[Path, ...] = (),
    verify_frame: bool = False,
    deep_check: bool = False,
    probes: dict | None = None,
    expected_seconds: float | None = None,
    requested_seconds: float | None = None,
    slice_seconds: tuple = (),
    invalid_slice=None,
    progress=None, task="", vendor: str | None = None,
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
        dahua = vendor == "dahua"
        requested = requested_seconds or expected_seconds
        expected = expected_seconds or requested
        gap = ""
        if cancelled and cancelled():
            return False, "已取消导出"
        signature, audio, duration = inspect(input_path)
        if dahua and enabled():
            _sample_packets(run, input_path, task, "源文件", cancelled)
            if parts:
                _sample_packets(run, parts[-1], task, "末分片", cancelled)
        source = ["-xerror", "-i", str(input_path)]
        timing = []
        if dahua and not parts:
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
            results = {input_path: (signature, audio, duration)}
            for index, part in enumerate((input_path, *parts)):
                if part in results and index:
                    return False, "录像分片重复"
                if progress:
                    progress(86 + index * 2 // (len(parts)+1), f"分析分片 {index+1}/{len(parts)+1}")
                if cancelled and cancelled():
                    return False, "已取消导出"
                relative = part.relative_to(input_path.parent).as_posix()
                if not re.fullmatch(r"(?:part-\d+/)?recording(?:_\d+)?\.mp4", relative, re.I):
                    return False, "录像分片名称异常"
                if index:
                    results[part] = inspect(part)
                trace("分析分片", task=task, index=index+1, total=len(parts)+1, file=relative,
                      size=part.stat().st_size, seconds=results[part][2], compatible=results[part][0] == signature)
            sources, lengths = [], {}
            for window, (_, files) in enumerate(groupby(results, key=lambda p: p.parent)):
                if progress:
                    progress(87, f"核对第 {window+1} 时段分卷时间戳…")
                try:
                    urls, times = _volume_sources(list(files), results, signature, inspect_file,
                                                 cancelled, log_cb, task)
                except ValueError as exc:
                    if invalid_slice and not (cancelled and cancelled()):
                        invalid_slice(window)
                    raise ValueError(f"第 {window+1} 时段：{exc}") from exc
                lengths.update(times)
                sources.extend(urls)
            duration = sum(lengths.values())
            if slice_seconds:
                _check_slices(lengths, slice_seconds, cancelled, invalid_slice)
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
            trace("源录像", task=task, seconds=duration, parts=len(parts)+1, requested=requested, vendor=vendor, codecs=codecs)
        if not parts and len(slice_seconds) > 1:
            return False, "缺少下载时段，未生成 MP4"
        if expected and duration and not duration_matches(duration, expected):
            return False, f"预计有效录像 {expected:.1f} 秒，源录像 {duration:.1f} 秒，请检查下载是否完整"
        # Optional mapping covers silent recordings without a failed first encode.
        codec = ["-c:a", "aac"]
        for i, name in enumerate(audio):
            if name == "aac":
                codec.extend([f"-c:a:{i}", "copy"])
        fast_audio = False
        if not dahua and audio and all(a in ("pcm_alaw", "pcm_mulaw") for a in audio):
            with input_path.open("rb") as stream:
                fast_audio = stream.read(4) == b"IMKH"
        preflight = fast_audio and (duration or expected or 0) >= _HIK_SCAN_SECONDS
        if fast_audio:
            codec.extend(["-aac_coder", "fast"])
            trace("海康音频编码", task=task, coder="fast", preflight=preflight)
        if preflight:
            if log_cb:
                log_cb("海康长录像，封装前核对视频包时间戳及内容")
            check = run(["-loglevel", "error", *source, "-map", "0:v:0", "-c:v", "copy",
                         "-f", "framehash", "pipe:1"], scan=report)
            if cancelled and cancelled():
                return False, "已取消导出"
            if check.returncode:
                return False, f"视频包预检失败：{check.stderr[-512:] or check.returncode}"
            duplicates, _ = check.plan
            trace("视频包预检完成", task=task, duplicates=len(duplicates))
            if duplicates:
                timing = _drop_duplicates(duplicates, log_cb)
                repaired = True
        if log_cb:
            log_cb("正在封装 MP4，保留视频及兼容的 AAC 音轨")
        args = ["-loglevel", "warning" if enabled() else "error", *source, "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy"]
        def encode(audio_codec):
            nonlocal repaired
            result = run([*args, *timing, *audio_codec, str(tmp_out)], duration=duration)
            if timing or preflight:
                return result
            if not result.returncode or not getattr(result, "non_monotonic", "non-monotonic" in result.stderr.lower()):
                return result
            if log_cb:
                log_cb("检测到 DTS 异常，正在核对视频包时间戳及内容")
            tmp_out.unlink(missing_ok=True)
            check = run(["-loglevel", "info" if dahua else "error", *source, "-map", "0:v:0", "-c:v", "copy",
                         "-f", "framehash", str(report)])
            if check.returncode:
                if (dahua and "non-monotonic" in check.stderr.lower()
                        and not (cancelled and cancelled())):
                    raise ValueError("大华录像时间戳回退，无法确认帧顺序，已停止自动封装。请保留 RAW 文件用于分析。")
                return check
            try:
                verify_seconds = None
                if (dahua and not parts and not audio and duration and expected
                        and len(signature) == 1 and signature[0][1].startswith("h264")):
                    metadata = check.stderr.split("Output #0", 1)[0]
                    if (re.search(r"^Input #0, dhav,", metadata, re.M)
                            and re.search(r"Stream #0:[^\n]*Video: h264[^\n]*, 25 fps,", metadata)):
                        verify_seconds = expected
                duplicates, ties = _packet_plan(report, cancelled, dhav_seconds=verify_seconds, task=task)
            except ValueError as exc:
                trace("视频包核对失败", task=task, reason=str(exc)[:100])
                raise
            trace("视频包核对完成", task=task, duplicates=len(duplicates))
            if ties:
                # Only isolated equal timestamps passed the full packet scan.
                # Keep every payload, preserve gaps and leave all other timestamps intact.
                if log_cb:
                    log_cb(f"大华录像有 {ties} 处不同帧共用时间戳，后一帧顺延 1 毫秒，保留全部视频帧")
                repaired = True
                return run([*args, "-video_track_timescale", "1000", "-bsf:v",
                            "setts=ts='if(eq(N,0),TS,max(TS,PREV_OUTDTS+1))'",
                            *audio_codec, str(tmp_out)], duration=duration)
            if not duplicates:
                if audio:
                    # The DTS error may belong to an AAC packet at the cut.
                    # Let the normal audio transcode fallback run.
                    return result
                raise ValueError("视频时间戳异常，未找到可安全移除的重复包")
            repaired = True
            return run([*args, *_drop_duplicates(duplicates, log_cb), *audio_codec, str(tmp_out)], duration=duration)

        result = encode(codec)
        copied = "copy" in codec
        if (fast_audio and result.returncode and "aac_coder" in result.stderr
                and not (cancelled and cancelled())):
            tmp_out.unlink(missing_ok=True)
            result = encode(["-c:a", "aac"])
        if result.returncode and result.stderr != "封装超时" and copied and not (cancelled and cancelled()):
            tmp_out.unlink(missing_ok=True)
            result = encode(["-c:a", "aac"])
            copied = False
        if result.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            if progress:
                progress(98, "正在校验 MP4 时长及音轨…")
            if parts or repaired or expected or verify_frame or deep_check:
                output, tracks, length = inspect(tmp_out)
                if dahua and enabled():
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
                                 "-threads:v", "2", "-i", str(tmp_out), "-t", "2", "-map", "0:v:0", "-f", "framecrc", "-"],
                                timeout=60)
                    if probe.returncode or not re.search(r"^\s*0,", probe.stdout, re.M):
                        return False, f"分片交界处 {boundary:.2f} 秒解码校验失败"
                if deep_check:
                    if progress:
                        progress(98, "正在全量解码校验视频和音频…")
                    decoded = run(["-v", "error", "-xerror", "-i", str(tmp_out),
                                   "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
                                  timeout=max(300, int(length * 3)))
                    if decoded.returncode or decoded.stderr.strip():
                        return False, "全量解码校验失败，未发布 MP4"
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
