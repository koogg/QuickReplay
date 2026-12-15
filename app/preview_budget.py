"""GUI-thread preview admission shared by the main window and video walls."""
from collections import Counter
from weakref import WeakValueDictionary


class PreviewBudget:
    def __init__(self):
        self.opening = WeakValueDictionary()
        self.cooldown = {}
        self.slow = {}

    def counts(self, now):
        for mapping in (self.cooldown, self.slow):
            for device, until in list(mapping.items()):
                if now >= until:
                    del mapping[device]
        return Counter(r.item[0] for r in self.opening.values())

    def start(self, request):
        self.opening[id(request)] = request

    def release(self, request):
        self.opening.pop(id(request), None)

    def limit(self, device, normal):
        if device in self.cooldown:
            return 0
        return min(normal, 2) if device in self.slow else normal

    def overflow(self, device, now):
        self.slow[device] = now + 90
        self.cooldown[device] = now + (30 if self.cooldown.get(device, 0) > now else 15)
        return self.cooldown[device]
