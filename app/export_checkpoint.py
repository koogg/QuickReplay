"""Preserve export metadata for manual recovery. Reuse only verified SDK time slices."""
import hashlib
import json
import re
from dataclasses import dataclass
from threading import BoundedSemaphore
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from app.media_timing import RecordingPlan


@dataclass(frozen=True)
class ArchivedExport:
    vendor: str | None
    channel: int
    start: datetime
    end: datetime
    plan: RecordingPlan


def recording_format(folder):
    source = folder / "recording.mp4"
    try:
        if folder.is_symlink() or folder.is_junction() or source.is_symlink() or not source.is_file():
            return None
        with source.open("rb") as stream:
            header = stream.read(12)
    except OSError:
        # Format is optional. A locked file must not prevent saving the checkpoint.
        return None
    if header[4:8] == b"ftyp":
        return "mp4"
    return {b"DHAV": "dhav", b"IMKH": "imkh", b"\0\0\1\xba": "mpeg-ps"}.get(header[:4])


def archived_export(folder):
    """Read local timing evidence without trusting manifest filenames or paths."""
    manifest = folder / "resume.json"
    if not manifest.exists():
        return None
    if folder.is_symlink() or folder.is_junction() or manifest.is_symlink() or manifest.stat().st_size > 4_000_000:
        raise ValueError("分片记录无效")
    try:
        data = json.loads(manifest.read_text("utf8"))
        task = data["task"]
        if task[0] == 1:
            return None
        version, _, _, channel, first, last, minutes, _, coverage = task
        vendor = data.get("vendor")
        if vendor not in (None, "hikvision", "dahua") or type(channel) is not int:
            raise ValueError
        start, end = datetime.fromisoformat(first), datetime.fromisoformat(last)
        if version != 2 or minutes not in (0, 30, 60) or not coverage or end-start > timedelta(days=366):
            raise ValueError
        records = [SimpleNamespace(start_time=start + timedelta(seconds=a), stop_time=start + timedelta(seconds=b))
                   for a, b in coverage]
        step = timedelta(minutes=minutes) if minutes else end - start
        plan = RecordingPlan.build(start, end, step, records)
        if [list(pair) for pair in plan.coverage] != coverage:
            raise ValueError
        return ArchivedExport(vendor, channel, start, end, plan)
    except (TypeError, KeyError, ValueError, OverflowError, IndexError) as exc:
        raise ValueError("无法确认分片原始时间范围") from exc


def archived_plan(folder):
    archive = archived_export(folder)
    return archive.plan if archive else None


def _files(folder):
    return [folder / "recording.mp4", *sorted(
        p for p in folder.glob("recording_*.mp4") if re.fullmatch(r"recording_\d+\.mp4", p.name)
    )]


_hash_slot = BoundedSemaphore(1)


def _digest(path, cancelled):
    check = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            if cancelled():
                return None
            check.update(block)
    return check.hexdigest()


class ExportCheckpoint:
    def __init__(self, path, device, channel, start, end, minutes, *, identity, plan, vendor=None):
        self.plan = plan
        self.vendor = vendor
        self.identity = identity
        self.task = [2, path.name, device, channel, start.isoformat(), end.isoformat(), minutes,
                     identity, [list(pair) for pair in plan.coverage]]
        self.records = {}
        self.pending = {}
        self.previous = {}
        self.used = set()
        self.invalid = set()
        if not identity:
            return
        # Never search in active .tmp directories. A retained archive is immutable.
        for folder in path.parent.glob("*.parts"):
            if not re.fullmatch(re.escape(path.stem) + r"\.[0-9a-f]{8}\.parts", folder.name):
                continue
            try:
                manifest = folder / "resume.json"
                if folder.is_symlink() or folder.is_junction() or manifest.is_symlink():
                    continue
                info = manifest.stat()
                if info.st_size > 4_000_000:
                    continue
                data = json.loads(manifest.read_text("utf8"))
                if (data["task"] != self.task or not isinstance(data["records"], dict)
                        or data.get("vendor") not in (None, vendor)):
                    continue
                self.used.add(folder)
                blocked = data.get("invalid", [])
                if isinstance(blocked, list):
                    for index in blocked:
                        if isinstance(index, str) and (index not in self.previous or info.st_mtime_ns > self.previous[index][0]):
                            self.previous[index] = info.st_mtime_ns, folder, None
                for index, record in data["records"].items():
                    if index not in self.previous or info.st_mtime_ns > self.previous[index][0]:
                        self.previous[index] = info.st_mtime_ns, folder, record
            except (OSError, KeyError, ValueError, TypeError):
                continue

    def remember(self, index, target):
        # Snapshot the completed slice without reading its video payload.
        self.pending[index] = {p.name: p.stat() for p in _files(target.parent)}

    @property
    def available(self):
        return bool(self.pending or self.records)

    def invalidate(self, index):
        self.invalid.add(str(index))
        self.pending.pop(index, None)
        self.records.pop(str(index), None)

    def verify(self, index, folder, cancelled):
        stats = self.pending[index]
        while not cancelled():
            if _hash_slot.acquire(timeout=.1):
                break
        else:
            return
        try:
            record = {}
            try:
                if folder.is_symlink() or folder.is_junction() or set(stats) != {p.name for p in _files(folder)}:
                    return
                for name, before in stats.items():
                    path = folder / name
                    if path.is_symlink() or not path.is_file() or not before.st_size:
                        break
                    now = path.stat()
                    if (now.st_ino, now.st_size, now.st_mtime_ns) != (
                            before.st_ino, before.st_size, before.st_mtime_ns):
                        break
                    digest = _digest(path, cancelled)
                    after = path.stat()
                    if not digest or (after.st_ino, after.st_size, after.st_mtime_ns) != (
                            now.st_ino, now.st_size, now.st_mtime_ns):
                        break
                    record[name] = [after.st_size, digest]
                else:
                    self.records[str(index)] = record
            except OSError:
                return
        finally:
            _hash_slot.release()

    def save(self, root, cancelled=lambda: False, progress=None):
        # Workers have drained before the archive is moved. Never trust a
        # partially hashed slice on the next retry, even with matching size.
        for pos, index in enumerate(self.pending, 1):
            if cancelled():
                break
            if str(index) in self.records:
                continue
            if progress:
                progress(f"校验保留分段 {pos}/{len(self.pending)}")
            self.verify(index, root if not index else root / f"part-{index:05}", cancelled)
        if self.available or self.invalid or self.vendor:
            tmp = root / ("resume-" + uuid4().hex + ".tmp")
            pending = {str(i) for i in self.pending} - self.records.keys()
            with tmp.open("x", encoding="utf8") as output:
                json.dump(dict(task=self.task, vendor=self.vendor, format=recording_format(root),
                               records=self.records, pending=sorted(pending),
                               invalid=sorted(self.invalid | pending)), output)
            tmp.replace(root / "resume.json")

    def restore(self, index, target, cancelled):
        entry = self.previous.get(str(index))
        if not entry:
            return False
        _, root, record = entry
        folder = root if not index else root / f"part-{index:05}"
        created = []
        try:
            if folder.is_symlink() or folder.is_junction() or not isinstance(record, dict):
                return False
            files = _files(folder)
            if set(record) != {p.name for p in files}:
                return False
            for source in files:
                if source.is_symlink() or not source.is_file():
                    return False
                size, digest = record[source.name]
                if size <= 0 or source.stat().st_size != size:
                    return False
                dest = target.parent / source.name
                # Copy while verifying. Never write through a link to a retained file.
                check = hashlib.sha256()
                with source.open("rb") as reader, dest.open("xb") as writer:
                    created.append(dest)
                    while block := reader.read(1024 * 1024):
                        if cancelled():
                            return False
                        check.update(block)
                        writer.write(block)
                if check.hexdigest() != digest:
                    return False
            created.clear()
            self.records[str(index)] = record
            self.used.add(root)
            return True
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            return False
        finally:
            for file in created:
                file.unlink(missing_ok=True)

    def published(self):
        # Keep the original failure archive intact for manual inspection.
        for folder in self.used:
            try:
                (folder / "resume.json").rename(folder / ("resumed-" + uuid4().hex[:8] + ".json"))
            except OSError:
                pass
