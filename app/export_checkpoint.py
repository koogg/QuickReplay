"""Recover only complete SDK time slices from a failed split export."""
import hashlib
import json
import re
from uuid import uuid4


def _files(folder):
    return [folder / "recording.mp4", *sorted(
        p for p in folder.glob("recording_*.mp4") if re.fullmatch(r"recording_\d+\.mp4", p.name)
    )]


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class ExportCheckpoint:
    def __init__(self, path, device, channel, start, end, minutes):
        self.task = [1, path.name, device, channel, start.isoformat(), end.isoformat(), minutes]
        self.records = {}
        self.pending = {}
        self.previous = {}
        self.used = set()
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
                if data["task"] != self.task or not isinstance(data["records"], dict):
                    continue
                self.used.add(folder)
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

    def save(self, root):
        # Only retained archives need digests. Exclude incomplete or changed files.
        for index, stats in self.pending.items():
            folder = root if not index else root / f"part-{index:05}"
            record = {}
            try:
                if folder.is_symlink() or folder.is_junction() or set(stats) != {p.name for p in _files(folder)}:
                    continue
                for name, before in stats.items():
                    path = folder / name
                    if path.is_symlink() or not path.is_file() or not before.st_size:
                        break
                    now = path.stat()
                    if (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                        break
                    digest = _digest(path)
                    after = path.stat()
                    if (after.st_size, after.st_mtime_ns) != (now.st_size, now.st_mtime_ns):
                        break
                    record[name] = [after.st_size, digest]
                else:
                    self.records[str(index)] = record
            except OSError:
                continue
        if self.records:
            tmp = root / ("resume-" + uuid4().hex + ".tmp")
            with tmp.open("x", encoding="utf8") as output:
                json.dump(dict(task=self.task, records=self.records), output)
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
