"""Four-channel ingestion engine.

Each channel runs on its own thread (one thread per core), receives the shared
recording as alternating long/short packets, occasionally stalls for up to
200 ms, then bursts through the backlog to rejoin the audio timeline. Samples
are streamed straight to per-channel disk files; only detected event indices
and packet boundaries stay resident.
"""
import argparse
import array
import json
import os
import random
import threading
import time

from .align import align_channels
from .detection import Detector
from .format import (
    CHANNEL_COUNT,
    EVENT,
    HEADER,
    LONG_PACKET,
    MAX_PAUSE_MS,
    PACKET,
    SAMPLE_RATE,
    SHORT_PACKET,
)

PAUSE_PROBABILITY = 0.20


def open_container(path):
    """Return header fields and per-channel byte offsets; nothing is buffered."""
    f = open(path, "rb", buffering=1 << 16)
    magic, version, channels, rate, n, half_width = HEADER.unpack(
        f.read(HEADER.size)
    )
    if magic != b"PRC1" or channels != CHANNEL_COUNT:
        f.close()
        raise ValueError("bad recording container")
    block_bytes = n * 2
    offsets = [HEADER.size + ch * block_bytes for ch in range(channels)]
    f.close()
    return rate, n, offsets


def read_rss_kb():
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    return 0


class RssMonitor(threading.Thread):
    def __init__(self, interval=0.5):
        super().__init__(daemon=True)
        self.interval = interval
        self.peak_kb = 0
        self.samples = 0
        self._stop_event = threading.Event()

    def run(self):
        while not self._stop_event.is_set():
            rss = read_rss_kb()
            self.samples += 1
            if rss > self.peak_kb:
                self.peak_kb = rss
            self._stop_event.wait(self.interval)

    def stop(self):
        self._stop_event.set()


def packet_size(packet_index):
    return LONG_PACKET if packet_index % 2 == 0 else SHORT_PACKET


def channel_worker(ch, rec_path, offset, n, out_dir, realtime, seed, stats):
    rng = random.Random(seed + ch * 1_000_003)
    detector = Detector()
    events = []
    packets = []
    pauses = 0
    paused_ms_total = 0.0
    paused_ms_max = 0.0

    # independent file handle per channel: a shared handle would let concurrent
    # seek/read calls from the four worker threads corrupt each other's position
    container = open(rec_path, "rb", buffering=1 << 16)
    stream_path = os.path.join(out_dir, f"stream_ch{ch}.i16")
    start = time.monotonic()
    processed = 0
    packet_index = 0
    with open(stream_path, "wb", buffering=1 << 16) as stream:
        while processed < n:
            size = min(packet_size(packet_index), n - processed)
            packets.append((processed, size))

            stall_ms = 0.0
            if rng.random() < PAUSE_PROBABILITY:
                stall_ms = rng.uniform(20.0, float(MAX_PAUSE_MS))
                pauses += 1
                paused_ms_total += stall_ms
                paused_ms_max = max(paused_ms_max, stall_ms)
                if realtime:
                    time.sleep(stall_ms / 1000.0)

            container.seek(offset + processed * 2)
            samples = array.array("h")
            samples.frombytes(container.read(size * 2))
            if len(samples) != size:
                raise IOError("truncated recording")
            stream.write(samples.tobytes())
            detector.scan(samples, processed, events)
            processed += size
            packet_index += 1

            if realtime:
                audio_due = start + processed / SAMPLE_RATE
                slack = audio_due - time.monotonic()
                if slack > 0:
                    time.sleep(slack)  # ahead of timeline; a prior stall means no sleep here
    container.close()

    with open(os.path.join(out_dir, f"events_ch{ch}.bin"), "wb") as f:
        f.write(b"".join(EVENT.pack(i) for i in events))
    with open(os.path.join(out_dir, f"packets_ch{ch}.bin"), "wb") as f:
        f.write(b"".join(PACKET.pack(first, size) for first, size in packets))

    stats[ch] = {
        "packets": len(packets),
        "events": len(events),
        "pauses": pauses,
        "paused_ms_total": round(paused_ms_total, 2),
        "paused_ms_max": round(paused_ms_max, 2),
        "stream_bytes": n * 2,
    }


def run(rec_path, out_dir, realtime=True, affinity=None):
    os.makedirs(out_dir, exist_ok=True)
    rate, n, offsets = open_container(rec_path)
    if affinity and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, affinity)

    stats = {}
    rss = RssMonitor()
    rss.start()
    wall_start = time.monotonic()
    threads = [
        threading.Thread(
            target=channel_worker,
            args=(ch, rec_path, offsets[ch], n, out_dir, realtime, 777, stats),
            name=f"ch{ch}",
            daemon=True,
        )
        for ch in range(CHANNEL_COUNT)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall_seconds = time.monotonic() - wall_start
    rss.stop()
    rss.join(timeout=2)

    channel_events = []
    for ch in range(CHANNEL_COUNT):
        path = os.path.join(out_dir, f"events_ch{ch}.bin")
        raw = open(path, "rb").read()
        channel_events.append(
            [EVENT.unpack_from(raw, off)[0] for off in range(0, len(raw), EVENT.size)]
        )

    groups = align_channels(channel_events)
    with open(os.path.join(out_dir, "groups.json"), "w") as f:
        json.dump(groups, f)
    with open(os.path.join(out_dir, "meta.json"), "w") as f:
        json.dump(
            {
                "sample_rate": rate,
                "samples_per_channel": n,
                "channels": CHANNEL_COUNT,
                "realtime": realtime,
                "wall_seconds": round(wall_seconds, 3),
                "audio_seconds": n / rate,
                "peak_rss_mib": round(rss.peak_kb / 1024, 2),
                "rss_samples": rss.samples,
                "affinity": sorted(
                    os.sched_getaffinity(0)
                )
                if hasattr(os, "sched_getaffinity")
                else None,
                "per_channel": stats,
                "groups": len(groups),
            },
            f,
            indent=2,
        )
    return stats, groups, rss.peak_kb, wall_seconds


def main():
    p = argparse.ArgumentParser(description="Run four-channel ingestion")
    p.add_argument("--rec", default="/workspace/pulse-data/recording.rec")
    p.add_argument("--out", default="/workspace/pulse-data/run")
    p.add_argument("--accelerated", action="store_true", help="no realtime pacing")
    p.add_argument("--cores", type=int, default=0, help="pin to first N cores (0=all)")
    args = p.parse_args()
    affinity = set(range(args.cores)) if args.cores else None
    stats, groups, peak_kb, wall = run(
        args.rec, args.out, realtime=not args.accelerated, affinity=affinity
    )
    print(json.dumps({"wall_seconds": round(wall, 2), "groups": len(groups),
                      "peak_rss_mib": round(peak_kb / 1024, 2),
                      "per_channel": stats}, indent=2))


if __name__ == "__main__":
    main()
