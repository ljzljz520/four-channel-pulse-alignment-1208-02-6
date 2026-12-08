"""Functional self-check and 15-minute soak validation.

Checks every requirement: single/overlay serving paths, per-channel original
timestamps, one-sample alignment, adjacent-hit separability, alternating long/
short packets with <=200 ms stalls, and the 110 MiB resident-memory budget.
"""
import argparse
import json
import os
import shutil
import tempfile
import time
import urllib.request

from . import ingest
from .format import (
    ALIGN_TOLERANCE,
    LONG_PACKET,
    MAX_PAUSE_MS,
    PACKET,
    SHORT_PACKET,
)
from .generate import generate
from .server import serve
from threading import Thread


def load_packets(run_dir, ch):
    raw = open(os.path.join(run_dir, f"packets_ch{ch}.bin"), "rb").read()
    return [PACKET.unpack_from(raw, off) for off in range(0, len(raw), PACKET.size)]


def check(condition, label, failures):
    if condition:
        print(f"  PASS {label}")
    else:
        print(f"  FAIL {label}")
        failures.append(label)


def verify_stream_integrity(rec_path, run_dir, n, failures):
    """Packet reassembly must reproduce the source recording byte-for-byte."""
    import struct as _struct
    header = _struct.Struct("<4sHHQQQ")
    with open(rec_path, "rb") as rec:
        rec.read(header.size)
        for ch in range(4):
            expected = rec.read(n * 2)
            with open(os.path.join(run_dir, f"stream_ch{ch}.i16"), "rb") as out:
                actual = out.read()
            check(actual == expected,
                  f"ch{ch} reassembled stream matches source recording", failures)


def validate(run_dir, truth, expect_realtime, memory_mib, failures):
    groups = json.load(open(os.path.join(run_dir, "groups.json")))
    meta = json.load(open(os.path.join(run_dir, "meta.json")))
    truths = truth["knocks"]

    check(len(groups) == len(truths),
          f"all physical hits recovered ({len(groups)}/{len(truths)})", failures)
    for g, t in zip(groups, truths):
        for ch, hit in enumerate(t["channels"]):
            check(g["channels"][str(ch)] == hit["index"],
                  f"group #{g['id']} ch{ch} original index matches truth", failures)
        check(g["spread"] <= ALIGN_TOLERANCE,
              f"group #{g['id']} alignment within one sample (spread={g['spread']})", failures)

    # adjacent real knocks remain two distinct groups
    gaps = [groups[i + 1]["ref_index"] - groups[i]["ref_index"]
            for i in range(len(groups) - 1)]
    check(any(g <= 60 for g in gaps), "adjacent knock pair stays distinguishable", failures)

    for ch in range(4):
        pkts = load_packets(run_dir, ch)
        sizes = [size for _, size in pkts[:-1]]
        alternating = all(
            sizes[i] == (LONG_PACKET if i % 2 == 0 else SHORT_PACKET)
            for i in range(len(sizes))
        )
        check(alternating, f"ch{ch} long/short packets alternate", failures)
        check(pkts[0][0] == 0 and
              all(pkts[i + 1][0] == pkts[i][0] + pkts[i][1]
                  for i in range(len(pkts) - 1)),
              f"ch{ch} packets cover stream with no gaps", failures)
        pc = meta["per_channel"][str(ch)]
        check(pc["paused_ms_max"] <= MAX_PAUSE_MS + 1e-9,
              f"ch{ch} no stall exceeds {MAX_PAUSE_MS} ms (max={pc['paused_ms_max']})",
              failures)
        check(pc["pauses"] > 0, f"ch{ch} observed random stalls", failures)

    check(meta["peak_rss_mib"] < memory_mib,
          f"peak RSS {meta['peak_rss_mib']} MiB < {memory_mib} MiB", failures)
    if expect_realtime:
        audio = meta["audio_seconds"]
        check(abs(meta["wall_seconds"] - audio) < audio * 0.05,
              f"soak wall time tracks {audio}s audio "
              f"(wall={meta['wall_seconds']}s)", failures)
    return groups, meta


def smoke_api(run_dir, port, failures):
    thread = Thread(target=serve, args=(run_dir, "127.0.0.1", port), daemon=True)
    thread.start()
    time.sleep(0.6)
    base = f"http://127.0.0.1:{port}"
    try:
        for path in ("/api/meta", "/api/groups", "/api/events", "/api/packets",
                     "/api/wave?ch=3&start=0&end=500",
                     "/api/wave?ch=0&start=100&end=900&max_points=100",
                     "/api/wave?ch=2&start=0&end=9000000&max_points=4000",
                     "/", "/app.js"):
            with urllib.request.urlopen(base + path, timeout=10) as resp:
                check(resp.status == 200, f"GET {path}", failures)
        with urllib.request.urlopen(
            base + "/api/wave?ch=0&start=0&end=9000000&max_points=4000"
        ) as resp:
            full = json.load(resp)
        check(len(full["values"]) <= 4000,
              "full-range wave stays bounded by max_points "
              f"({len(full['values'])} points)", failures)
        with urllib.request.urlopen(base + "/api/groups") as resp:
            groups = json.load(resp)
        g0 = groups[0]
        with urllib.request.urlopen(base + "/api/events") as resp:
            events = json.load(resp)
        for ch, index in g0["channels"].items():
            check(index in events[int(ch)],
                  f"API exposes ch{ch} original timestamp for group #0", failures)
    finally:
        pass


def run(work_dir, seconds, knocks, realtime, memory_mib, port):
    failures = []
    rec_dir = os.path.join(work_dir, "rec")
    run_dir = os.path.join(work_dir, "run")
    print(f"[1/3] generating {seconds}s synchronized recording")
    generate(rec_dir, seconds=seconds, knocks=knocks, adj_pairs=2, seed=4242)
    truth = json.load(open(os.path.join(rec_dir, "truth.json")))

    print("[2/3] ingesting four channels" + (" (realtime soak)" if realtime else " (accelerated)"))
    affinity = set(range(4))
    stats, groups, peak_kb, wall = ingest.run(
        os.path.join(rec_dir, "recording.rec"), run_dir,
        realtime=realtime, affinity=affinity,
    )
    print(f"      wall={wall:.2f}s groups={len(groups)} rss={peak_kb / 1024:.1f} MiB")
    print("[3/3] validating")
    validate(run_dir, truth, realtime, memory_mib, failures)
    verify_stream_integrity(
        os.path.join(rec_dir, "recording.rec"), run_dir,
        truth["samples_per_channel"], failures,
    )
    smoke_api(run_dir, port, failures)

    if failures:
        print(f"\nSELF-CHECK FAILED: {len(failures)} issue(s)")
        for f in failures:
            print("  -", f)
        raise SystemExit(1)
    print("\nALL CHECKS PASSED")


def main():
    p = argparse.ArgumentParser(description="Bench self-check / soak")
    p.add_argument("--work", default=None)
    p.add_argument("--seconds", type=int, default=30)
    p.add_argument("--knocks", type=int, default=40)
    p.add_argument("--soak", action="store_true", help="full 15-minute realtime soak")
    p.add_argument("--memory-mib", type=float, default=110)
    p.add_argument("--port", type=int, default=8091)
    args = p.parse_args()
    if args.soak:
        args.seconds, args.knocks, args.realtime = 900, 140, True
        work = args.work or "/workspace/pulse-data/soak"
    else:
        args.realtime = False
        work = args.work or tempfile.mkdtemp(prefix="pulsebench-")
    shutil.rmtree(work, ignore_errors=True)
    run(work, args.seconds, args.knocks, args.realtime, args.memory_mib, args.port)


if __name__ == "__main__":
    main()
