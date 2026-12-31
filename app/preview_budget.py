"""GUI-thread preview admission shared by the main window and video walls."""
from collections import Counter, deque
from weakref import WeakValueDictionary


class PreviewBudget:
    def __init__(self):
        self.opening = WeakValueDictionary()
        self.cooldown = {}
        self.slow = {}
        self.quick = {}
        self.recoveries = deque()

    def retry_after(self, device, now):
        """Limit repeated failures across grids without throttling initial opens."""
        while self.recoveries and self.recoveries[0][0] <= now - 10:
            self.recoveries.popleft()
        recent = [stamp for stamp, owner in self.recoveries if owner == device]
        if len(recent) >= 12:
            return recent[0] + 10
        if len(self.recoveries) >= 36:
            return self.recoveries[0][0] + 10
        self.recoveries.append((now, device))
        return now

    def counts(self, now):
        for request in list(self.opening.values()):
            if request.cancelled.is_set() and request.future.done():
                self.release(request)
        for device, (_, expires) in list(self.quick.items()):
            if now >= expires or device in self.slow:
                del self.quick[device]
        for mapping in (self.cooldown, self.slow):
            for device, until in list(mapping.items()):
                if now >= until:
                    del mapping[device]
        return Counter(r.item[0] for r in self.opening.values())

    def start(self, request):
        self.opening[id(request)] = request

    def release(self, request):
        self.opening.pop(id(request), None)

    def observe(self, device, elapsed, now):
        if not 0 <= elapsed < 0.8 or device in self.slow:
            self.quick.pop(device, None)
            return
        count, expiry = self.quick.get(device, (0, 0))
        self.quick[device] = (min(8, count + 1) if expiry > now else 1, now + 60)

    def limit(self, device, normal, ceiling=None):
        if device in self.cooldown:
            return 0
        if device in self.slow:
            return min(normal, 2)
        count, _ = self.quick.get(device, (0, 0))
        return min(ceiling or normal, normal + 2 * (count // 4))

    def overflow(self, device, now):
        self.slow[device] = now + 90
        self.cooldown[device] = now + (30 if self.cooldown.get(device, 0) > now else 15)
        return self.cooldown[device]
