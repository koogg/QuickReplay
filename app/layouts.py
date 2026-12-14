"""Grid geometry is independent of devices, Qt widgets and SDK handles."""
from dataclasses import asdict, dataclass, replace
import json
from math import isqrt
from uuid import uuid4

Cell = tuple[int, int, int, int]
SIDES = (2, 3, 4, 5, 6, 8)


def grid_cells(size):
    if size in (6, 8):
        n = size // 2
        return [(0, 0, n-1, n-1), *((r, n-1, 1, 1) for r in range(n-1)),
                *((n-1, c, 1, 1) for c in range(n))]
    side = isqrt(size)
    if not side or side * side != size:
        raise ValueError("不是标准网格")
    return [(*divmod(i, side), 1, 1) for i in range(size)]


def points(cell):
    r, c, h, w = cell
    return {(y, x) for y in range(r, r+h) for x in range(c, c+w)}


@dataclass(frozen=True)
class Layout:
    id: str
    name: str
    side: int
    cells: tuple[Cell, ...]
    focus: tuple[int, ...] = ()

    @classmethod
    def standard(cls, size):
        side = size // 2 if size in (6, 8) else max(2, isqrt(size))
        cells = tuple(grid_cells(size)) if size != 1 else ((0, 0, 2, 2),)
        return cls("", "", side, cells)

    @classmethod
    def parse(cls, data, *, external=False):
        if not isinstance(data, dict):
            raise ValueError("布局数据无效")
        key = "" if external else data.get("id")
        name, side = data.get("name"), data.get("side")
        rows, focus = data.get("cells"), data.get("focus", [])
        if (not external and (not isinstance(key, str) or not key.strip() or len(key) > 64)
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 60
                or type(side) is not int or side not in SIDES
                or not isinstance(rows, list) or not 1 <= len(rows) <= side * side
                or not isinstance(focus, list) or len(focus) > len(rows)
                or any(type(i) is not int or not 0 <= i < len(rows) for i in focus)
                or len(set(focus)) != len(focus)):
            raise ValueError("布局名称、网格或重点窗口无效")
        occupied = set()
        cells = []
        for row in rows:
            if not isinstance(row, list) or len(row) != 4 or any(type(i) is not int for i in row):
                raise ValueError("窗口坐标无效")
            r, c, h, w = row
            if min(r, c) < 0 or min(h, w) < 1 or r+h > side or c+w > side:
                raise ValueError("窗口超出网格")
            area = points(row)
            if occupied & area:
                raise ValueError("窗口重叠")
            occupied.update(area)
            cells.append(tuple(row))
        if len(occupied) != side * side or cells != sorted(cells):
            raise ValueError("窗口未覆盖整个网格或顺序无效")
        return cls(key, name.strip(), side, tuple(cells), tuple(focus))

    def geometry(self):
        data = asdict(self)
        del data["id"]
        return data

    def export_bytes(self):
        return json.dumps({"format": "QuickReplay.layout.v1", **self.geometry()},
                          ensure_ascii=False, indent=2).encode()

    @classmethod
    def read(cls, path):
        with path.open("rb") as f:
            raw = f.read(65537)
        if len(raw) > 65536:
            raise ValueError("布局文件超过 64 KiB")
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError) as e:
            raise ValueError("布局文件格式错误") from e
        if not isinstance(data, dict) or data.get("format") != "QuickReplay.layout.v1":
            raise ValueError("不支持该布局文件")
        return replace(cls.parse(data, external=True), id=uuid4().hex)

    def change(self, selection, action):
        area = points(selection)
        hits = [cell for cell in self.cells if area & points(cell)]
        if not hits or any(not points(cell) <= area for cell in hits):
            raise ValueError("选区切到了已有窗口，请先拆分或选中完整窗口。")
        focused = {self.cells[i][:2] for i in self.focus}
        remaining = set(self.cells) - set(hits)
        if action == "merge":
            if len(hits) < 2:
                raise ValueError("请框选至少两个窗口。")
            remaining.add(selection)
            if any(cell[:2] in focused for cell in hits):
                focused.add(selection[:2])
        elif action == "split":
            remaining.update((*p, 1, 1) for p in area)
        elif action == "focus":
            remaining.update(hits)
            focused.symmetric_difference_update(cell[:2] for cell in hits)
        else:
            raise ValueError("无效的编辑操作")
        cells = tuple(sorted(remaining))
        return replace(self, cells=cells, focus=tuple(i for i, cell in enumerate(cells) if cell[:2] in focused))

    def priority(self, limit):
        order = sorted(range(len(self.cells)), key=lambda i: -(self.cells[i][2] * self.cells[i][3]))
        large = [i for i in order if self.cells[i][2:] != (1, 1)]
        return tuple(dict.fromkeys((*self.focus, *large)))[:limit]


def remap_positions(old, new, positions):
    """Keep the top-left channel of each merge. Queue displaced channels after existing pages."""
    if old.side != new.side or old.cells == new.cells:
        return list(positions)
    destinations = {cell[:2]: i for i, cell in enumerate(new.cells)}
    result, overflow = [], []
    for start in range(0, len(positions), len(old.cells)):
        page = [None] * len(new.cells)
        for cell, ref in zip(old.cells, positions[start:start + len(old.cells)]):
            if cell[:2] in destinations:
                page[destinations[cell[:2]]] = ref
            elif ref is not None:
                overflow.append(ref)
        result.extend(page)
    return result + overflow
