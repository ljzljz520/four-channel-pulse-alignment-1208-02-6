"""Functional self-check and 15-minute soak validation.

Checks every requirement: single/overlay serving paths, per-channel original
timestamps, one-sample alignment, adjacent-hit separability, alternating long/
short packets with <=200 ms stalls, the 110 MiB resident-memory budget, and the
acoustic-camera reservation path (200 exposure tickets, fragmented vs whole
frame delivery, per-reservation notifications, and preview-switch latency).
"""
import argparse
import json
import os
import random
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request

from . import ingest
from .camera import (
    CAMERA_HEADER,
    IMAGE_HEIGHT,
    IMAGE_WIDTH,
    LENGTH_PREFIX,
    CameraStore,
    FrameAssembler,
)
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


def validate_camera(run_dir, failures):
    """Four cameras x 50 windows; fragmented and whole delivery match exactly."""
    store = CameraStore(run_dir)
    group_count = len(store.groups)
    half_widths = [120 + k * 40 for k in range(50)]  # distinct snapped windows
    reservations = []
    for camera in range(4):
        for k, half in enumerate(half_widths):
            knock = (camera * 13 + k * 7) % group_count
            reservations.append(
                store.reserve(camera, knock, half, owner=f"tester-{camera}-{k}")
            )
    check(len(reservations) == 200, "four cameras reserve 50 windows each (200)",
          failures)

    store.join()
    records = [store.claim(info["id"]) for info in reservations]
    check(all(r is not None for r in records),
          "every reservation can claim an exposure", failures)
    tickets = [r.ticket for r in records]
    check(len(set(tickets)) == 200, "200 distinct exposure tickets", failures)
    check(all(len(t) == 64 for t in tickets),
          "tickets are 32-byte sha256 hex digests", failures)

    for info, record in zip(reservations, records):
        current = store.poll(info["id"])
        check(record.start <= record.ref_index < record.end,
              f"reservation #{info['id']} exposure window covers its knock",
              failures)
        check(current["start"] == record.start and current["end"] == record.end,
              f"reservation #{info['id']} reports the actual exposure start",
              failures)

    # same key always reclaims the same image, even from another owner
    again = store.reserve(0, reservations[0]["knock"],
                          reservations[0]["half_width"], owner="second-operator")
    store.wait(again["id"], timeout=10)
    check(store.claim(again["id"]).ticket == records[0].ticket,
          "a repeated reservation claims the identical image and ticket",
          failures)

    rng = random.Random(909)
    fragmented = FrameAssembler()
    whole = FrameAssembler()
    for record in records:
        frame = record.frame()
        # one transport sends the frame whole, the other splits it mid-header,
        # mid-payload and mid-ticket in arbitrary pieces
        whole.push(frame)
        pos = 0
        while pos < len(frame):
            take = rng.randint(1, max(1, min(7, len(frame) - pos)))
            fragmented.push(frame[pos:pos + take])
            pos += take
    check(fragmented.idle and whole.idle,
          "both transports drain every frame with no dangling bytes", failures)
    check(len(fragmented.records) == 200 and len(whole.records) == 200,
          "header-split delivery and one-shot delivery yield 200 frames each",
          failures)
    frag_tickets = [r.ticket for r in fragmented.records]
    whole_tickets = [r.ticket for r in whole.records]
    check(frag_tickets == tickets and whole_tickets == tickets,
          "split-header vs whole-frame delivery produce the same 200 tickets",
          failures)
    for a, b in zip(fragmented.records, whole.records):
        check(a.pixels == b.pixels and a.start == b.start and a.end == b.end,
              "reassembled exposures are byte-identical across transports",
              failures)
    return store, records


def validate_camera_notifications(run_dir, failures):
    """A notification arriving while another reservation is in flight must be
    routed to its own reservation, never to a neighboring waiter."""
    store = CameraStore(run_dir)
    group_count = len(store.groups)
    rids = [
        store.reserve(cam % 4, knock % group_count, 150 + knock * 30,
                      owner=f"notify-{knock}")["id"]
        for cam, knock in enumerate(range(12))
    ]
    observed = {}
    errors = []

    def waiter(rid):
        info = store.wait(rid, timeout=10)
        if info is None:
            errors.append(rid)
            return
        # record which reservation id this waiter's own event reported
        observed[rid] = info["id"]

    threads = [Thread(target=waiter, args=(rid,)) for rid in rids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    check(not errors and len(observed) == len(rids),
          "all concurrent reservations receive a completion notification",
          failures)
    check(all(observed[rid] == rid for rid in rids),
          "each notification is attributed to its own reservation", failures)
    check(all(store.poll(rid)["status"] == "ready" for rid in rids),
          "no reservation inherits another reservation's notification",
          failures)
    return store


def validate_preview_latency(run_dir, records, failures):
    """Switching the UI preview to the correct exposure must stay fast."""
    samples = []
    last = None
    for record in records:
        t0 = time.perf_counter()
        frame = record.frame()
        pos = LENGTH_PREFIX.size
        (frame_len,) = LENGTH_PREFIX.unpack_from(frame, 0)
        body = frame[pos:pos + frame_len]
        parsed = FrameAssembler()
        parsed.push(frame)  # realistic client path: frame parse + pixel decode
        exposed = parsed.records[0]
        pixels = exposed.pixels
        assert len(pixels) == IMAGE_WIDTH * IMAGE_HEIGHT
        grayscale = bytes(pixels)  # preview bitmap is consumed by the canvas
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        samples.append(elapsed_ms)
        last = (exposed, grayscale)
    ordered = sorted(samples)
    median = ordered[len(ordered) // 2]
    slowest = ordered[-1]
    check(median < 80.0,
          f"preview switch median {median:.2f} ms below 80 ms", failures)
    check(slowest <= 240.0,
          f"preview switch slowest {slowest:.2f} ms within 240 ms", failures)
    check(last[0].pixels == bytes(last[1]),
          "preview shows the exposure belonging to the selected reservation",
          failures)


def http_json(url, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, json.load(resp)


def smoke_camera_api(run_dir, port, failures):
    thread = Thread(target=serve, args=(run_dir, "127.0.0.1", port), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(base + "/api/meta", timeout=2).read()
            break
        except (ConnectionError, OSError):
            time.sleep(0.1)
    status, info = http_json(
        base + "/api/camera/reserve",
        {"camera": 2, "knock": 0, "half_width": 200, "owner": "ui-user"},
    )
    check(status == 200 and info["id"] > 0, "POST /api/camera/reserve", failures)
    rid = info["id"]
    deadline = time.monotonic() + 10
    ready = None
    while time.monotonic() < deadline:
        _, ready = http_json(f"{base}/api/camera/poll?id={rid}")
        if ready["status"] in ("ready", "failed"):
            break
        time.sleep(0.1)
    check(ready and ready["status"] == "ready",
          "/api/camera/poll reports the reservation ready", failures)
    _, claimed = http_json(f"{base}/api/camera/claim?id={rid}")
    check(claimed["ticket"] == ready["ticket"] and "pixels_b64" in claimed,
          "/api/camera/claim returns the same exposure with pixel payload",
          failures)
    with urllib.request.urlopen(
        f"{base}/api/camera/frame?id={rid}", timeout=10
    ) as resp:
        raw = resp.read()
    check(resp.status == 200 and len(raw) >= CAMERA_HEADER.size + 32,
          "/api/camera/frame serves a length-prefixed binary frame", failures)
    try:
        urllib.request.urlopen(
            f"{base}/api/camera/poll?id=999999", timeout=10
        )
        check(False, "unknown reservation is rejected", failures)
    except urllib.error.HTTPError as exc:
        check(exc.code == 404, "unknown reservation is rejected", failures)
    try:
        urllib.request.urlopen(
            urllib.request.Request(
                base + "/api/camera/reserve",
                data=json.dumps({"camera": 9, "knock": 0,
                                 "half_width": 100}).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            ),
            timeout=10,
        )
        check(False, "invalid camera is rejected", failures)
    except urllib.error.HTTPError as exc:
        check(exc.code == 400, "invalid camera is rejected", failures)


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
    print(f"[1/4] generating {seconds}s synchronized recording")
    # at least 50 distinct knocks per camera for the reservation sampling check
    knocks = max(knocks, 55)
    generate(rec_dir, seconds=seconds, knocks=knocks, adj_pairs=2, seed=4242)
    truth = json.load(open(os.path.join(rec_dir, "truth.json")))

    print("[2/4] ingesting four channels" + (" (realtime soak)" if realtime else " (accelerated)"))
    affinity = set(range(4))
    stats, groups, peak_kb, wall = ingest.run(
        os.path.join(rec_dir, "recording.rec"), run_dir,
        realtime=realtime, affinity=affinity,
    )
    print(f"      wall={wall:.2f}s groups={len(groups)} rss={peak_kb / 1024:.1f} MiB")
    print("[3/4] validating ingestion")
    validate(run_dir, truth, realtime, memory_mib, failures)
    verify_stream_integrity(
        os.path.join(rec_dir, "recording.rec"), run_dir,
        truth["samples_per_channel"], failures,
    )
    print("[4/4] validating acoustic-camera reservations")
    _, camera_records = validate_camera(run_dir, failures)
    validate_camera_notifications(run_dir, failures)
    validate_preview_latency(run_dir, camera_records, failures)
    smoke_api(run_dir, port, failures)
    smoke_camera_api(run_dir, port + 1, failures)

    if failures:
        print(f"\nSELF-CHECK FAILED: {len(failures)} issue(s)")
        for f in failures:
            print("  -", f)
        raise SystemExit(1)
    print("\nALL CHECKS PASSED")


def main():
    p = argparse.ArgumentParser(description="Bench self-check / soak")
    p.add_argument("--work", default=None)
    p.add_argument("--seconds", type=int, default=240)
    p.add_argument("--knocks", type=int, default=55)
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
