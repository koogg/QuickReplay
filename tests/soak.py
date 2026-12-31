"""Bounded Windows soak test of the real router with simulated native handles."""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.device_sdk import DeviceSDK
from app.diagnostics import process_resources
from test_client import SimulatedSDK


def resources():
    result = process_resources()
    if not result:
        raise OSError("Windows resource counters unavailable")
    return result


class Recorder(SimulatedSDK):
    def start_download_by_time(self, user, channel, start, end, path):
        self.next_handle += 1
        return self.next_handle

    def stop_download(self, handle):
        pass


def cycle(router, backend, channels):
    start = datetime(2026, 1, 1, 9)
    end = start + timedelta(minutes=10)
    session = router.login("simulated", 8000, "", "").user_id
    previews = [router.start_realplay(session, i + 33, 0, stream_type=1) for i in range(channels)]
    for i in range(9):
        stream = router.start_playback_by_time(session, i + 33, start, end, 0)
        router.try_playback_status(stream, True, True)
        router.stop_playback(stream)
    router.start_download_by_time(session, 33, start, end, None)
    for stream in previews[::2]:
        router.stop_realplay(stream)
    # Logout also has to drain the unfinished download and remaining previews.
    router.logout(session)
    state = router.resource_snapshot()
    if any(state.values()) or backend.live:
        raise RuntimeError(f"resources retained after logout: {state}")
    backend.playback_starts.clear()
    backend.logins.clear()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--cycles", type=int, default=500)
    cli.add_argument("--channels", type=int, choices=(1, 4, 9, 16, 32, 64), default=16)
    cli.add_argument("--interval", type=float, default=0)
    cli.add_argument("--max-private-mib", type=int, default=32)
    cli.add_argument("--max-handles", type=int, default=8)
    cli.add_argument("--max-ms", type=float, help="maximum average cycle time, excluding sleep")
    args = cli.parse_args()
    if args.cycles < 1 or args.interval < 0:
        cli.error("invalid cycles or interval")
    backend = Recorder()
    router = DeviceSDK(backend, None)
    try:
        for _ in range(10):
            cycle(router, backend, args.channels)
        resources()
        initial = resources()
        elapsed = 0.0
        for i in range(1, args.cycles + 1):
            began = time.perf_counter()
            cycle(router, backend, args.channels)
            elapsed += time.perf_counter() - began
            if i % 100 == 0 or i == args.cycles:
                sample = resources()
                delta = {k: sample[k] - initial[k] for k in initial}
                ms = elapsed * 1000 / i
                print(json.dumps(dict(cycles=i, average_ms=round(ms, 3), growth=delta)), flush=True)
                if (delta["private"] > args.max_private_mib * 1024**2
                        or delta["handles"] > args.max_handles
                        or any(delta[k] > 0 for k in ("threads", "gdi", "user"))
                        or (args.max_ms is not None and ms > args.max_ms)):
                    return 1
            if args.interval and i < args.cycles:
                time.sleep(args.interval)
        return 0
    finally:
        router.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
