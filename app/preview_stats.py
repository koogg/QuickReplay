"""One summary per page load. Refreshing display names is not a new load."""
from collections import Counter


class PageStats:
    def __init__(self, source, emit):
        self.source = source
        self.emit = emit
        self.key = None
        self.active = False
        self.activation = None

    def begin(self, page, items, stopped, now):
        targets = {i: (a[0], a[2], a[3]) for i, a in enumerate(items)
                   if a and a[3] >= 0 and (a[0], a[3]) not in stopped}
        key = page, targets
        if key == self.key:
            return
        if self.active and self.key[0] == page:
            previous = self.key[1]
            if ({i: (t[0], t[2]) for i, t in previous.items()}
                    == {i: (t[0], t[2]) for i, t in targets.items()}):
                # A wall may receive one login result per recorder. Keep its original clock.
                for i, target in targets.items():
                    if previous[i] != target:
                        self.ready.discard(i)
                        self.data_only.discard(i)
                        self.causes.pop(i, None)
                        if target[1] < 0:
                            self.causes[i] = "离线"
                if self.activation and any(t[0] == self.activation[0] and t[1] >= 0 for t in targets.values()):
                    self.click = self.activation[1]
                    self.activation = None
                self.key = key
                return
        self.finish("切换页面", now)
        if not targets:
            return
        self.key = key
        self.active = True
        self.snapshot = False
        self.started = now
        self.first = self.ninety = None
        self.click = None
        if self.activation and any(t[0] == self.activation[0] and t[1] >= 0 for t in targets.values()):
            self.click = self.activation[1]
            self.activation = None
        self.title = f"{self.source} 第{page + 1}页 " + "、".join(dict.fromkeys(items[i][1] for i in targets))
        self.ready = set()
        self.data_only = set()
        self.causes = {i: "离线" for i, target in targets.items() if target[1] < 0}

    def issue(self, idx, cause):
        if self.active and idx in self.key[1]:
            self.causes[idx] = cause

    def update(self, requests, now):
        if not self.active:
            return
        for i, target in self.key[1].items():
            req = requests.get(i)
            if req and req.ready and (req.item[0], req.item[2], req.item[3]) == target:
                self.ready.add(i)
                if not req.has_counter:
                    self.data_only.add(i)
                if self.first is None:
                    self.first = now
        if self.ninety is None and len(self.ready) * 10 >= len(self.key[1]) * 9:
            self.ninety = now
        if len(self.ready) == len(self.key[1]):
            self.report("全部就绪", now)
            self.active = False
        elif not self.snapshot and now - self.started >= 15:
            self.snapshot = True
            self.report("15秒快照", now)

    def report(self, status, now):
        targets = self.key[1]
        missing = Counter(self.causes.get(i, "排队或起播中") for i in targets if i not in self.ready)
        total, count = len(targets), len(self.ready)
        first = "未就绪" if self.first is None else f"{(self.first-self.started)*1000:.0f} ms"
        parts = [self.title, status, f"就绪 {count}/{total} ({count/total:.0%})", f"首路 {first}",
                 f"页面耗时 {(now-self.started)*1000:.0f} ms"]
        if self.ninety is not None:
            parts.append(f"90%就绪 {(self.ninety-self.started)*1000:.0f} ms")
        if self.click is not None:
            parts.append(f"含登录等待 {(now-self.click)*1000:.0f} ms")
        if self.data_only:
            parts.append(f"按收包判断 {len(self.data_only)} 路")
        parts.extend(f"{reason} {num} 路" for reason, num in missing.items())
        self.emit("INFO", "预览统计 · " + " · ".join(parts))

    def finish(self, reason, now):
        if self.active:
            self.report(reason, now)
        self.active = False
        self.key = None
