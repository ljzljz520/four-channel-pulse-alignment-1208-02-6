"""Acoustic-camera reservation sampling on top of the four-channel pulse bench.

A reservation names an instrument (one of the four camera positions), a knock
ordinal (a physical-hit group id) and an exposure window half-width. The store
renders one deterministic grayscale exposure from that instrument's stream and
hands every claimer of the same reservation the identical image; the binary
record header carries the actual exposure start so it can be compared with the
nominal knock instant.

Records travel as length-prefixed frames. FrameAssembler tolerates arbitrary
transport fragmentation: a record header split across many packets and a frame
delivered whole reassemble to byte-identical exposure tickets.
"""
import array
import base64
import hashlib
import hmac
import json
import os
import queue
import struct
import threading
from dataclasses import dataclass

from .format import CHANNEL_COUNT

CAMERA_MAGIC = b"ACAM"
CAMERA_VERSION = 1
EXPOSURE_GRID_SAMPLES = 100  # exposure starts/ends snap to a 10 ms grid
IMAGE_WIDTH = 64
IMAGE_HEIGHT = 64
TICKET_BYTES = 32

LENGTH_PREFIX = struct.Struct("<I")
# magic, version, camera, rate, width, height, knock, start, end, ref_index
CAMERA_HEADER = struct.Struct("<4sHHIIIQQQQ")


@dataclass(frozen=True)
class ExposureRecord:
    camera: int
    knock: int
    start: int
    end: int
    ref_index: int
    rate: int
    width: int
    height: int
    pixels: bytes
    ticket: str

    def header_bytes(self):
        return CAMERA_HEADER.pack(
            CAMERA_MAGIC, CAMERA_VERSION, self.camera, self.rate,
            self.width, self.height, self.knock, self.start, self.end,
            self.ref_index,
        )

    def frame_body(self):
        return self.header_bytes() + self.pixels + bytes.fromhex(self.ticket)

    def frame(self):
        body = self.frame_body()
        return LENGTH_PREFIX.pack(len(body)) + body

    def to_json(self):
        return {
            "camera": self.camera,
            "knock": self.knock,
            "start": self.start,
            "end": self.end,
            "ref_index": self.ref_index,
            "rate": self.rate,
            "width": self.width,
            "height": self.height,
            "ticket": self.ticket,
            "pixels_b64": base64.b64encode(self.pixels).decode("ascii"),
        }


def plan_window(ref_index, half_width, total_samples):
    """Snap the requested exposure window onto the fixed sample grid.

    The returned start is the actual exposure start, which can lead the nominal
    knock by up to one grid period; callers display it against ref_index.
    """
    raw_start = max(0, ref_index - half_width)
    start = raw_start - raw_start % EXPOSURE_GRID_SAMPLES
    end = min(total_samples, ref_index + half_width)
    rem = end % EXPOSURE_GRID_SAMPLES
    if rem:
        end = min(total_samples, end + EXPOSURE_GRID_SAMPLES - rem)
    if end <= start:
        raise ValueError("exposure window is empty after clipping")
    return start, end


def render_pixels(samples, width, height, seed):
    """Deterministic grayscale exposure: same window always yields same pixels."""
    n = len(samples)
    if n == 0:
        raise ValueError("empty exposure window")
    pixels = bytearray(width * height)
    i = 0
    for py in range(height):
        row = (py * 2654435761 + seed) % n
        for px in range(width):
            pixels[i] = (samples[(row + px * 40503) % n] + 32768) >> 8
            i += 1
    return bytes(pixels)


def parse_frame(body):
    """Parse one length-prefix-stripped frame and verify its exposure ticket."""
    if len(body) < CAMERA_HEADER.size + TICKET_BYTES:
        raise ValueError("truncated camera frame")
    header = body[:CAMERA_HEADER.size]
    (magic, version, camera, rate, width, height,
     knock, start, end, ref_index) = CAMERA_HEADER.unpack(header)
    if magic != CAMERA_MAGIC:
        raise ValueError("bad camera record magic")
    if version != CAMERA_VERSION:
        raise ValueError("unsupported camera record version")
    pixel_count = width * height
    if len(body) != CAMERA_HEADER.size + pixel_count + TICKET_BYTES:
        raise ValueError("camera frame length mismatch")
    pixels = body[CAMERA_HEADER.size:CAMERA_HEADER.size + pixel_count]
    digest = body[CAMERA_HEADER.size + pixel_count:]
    if not hmac.compare_digest(
        hashlib.sha256(header + pixels).digest(), digest
    ):
        raise ValueError("exposure ticket mismatch")
    return ExposureRecord(
        camera=camera, knock=knock, start=start, end=end,
        ref_index=ref_index, rate=rate, width=width, height=height,
        pixels=pixels, ticket=digest.hex(),
    )


class FrameAssembler:
    """Reassembles length-prefixed frames from arbitrarily fragmented bytes."""

    def __init__(self):
        self._buf = bytearray()
        self.records = []

    def push(self, data):
        self._buf.extend(data)
        while len(self._buf) >= LENGTH_PREFIX.size:
            (frame_len,) = LENGTH_PREFIX.unpack_from(self._buf, 0)
            if frame_len < CAMERA_HEADER.size + TICKET_BYTES:
                raise ValueError("impossible camera frame length")
            if len(self._buf) < LENGTH_PREFIX.size + frame_len:
                break
            body = bytes(
                self._buf[LENGTH_PREFIX.size:LENGTH_PREFIX.size + frame_len]
            )
            del self._buf[:LENGTH_PREFIX.size + frame_len]
            self.records.append(parse_frame(body))

    @property
    def idle(self):
        return not self._buf


class CameraStore:
    """Thread-safe reservation store; one background worker fulfills jobs.

    Each reservation gets its own event, so a notification completing while
    another reservation is also in flight can only ever wake that reservation's
    own waiters.
    """

    def __init__(self, data_dir, width=IMAGE_WIDTH, height=IMAGE_HEIGHT):
        self.data_dir = data_dir
        with open(os.path.join(data_dir, "meta.json")) as f:
            meta = json.load(f)
        self.rate = meta["sample_rate"]
        self.total_samples = meta["samples_per_channel"]
        with open(os.path.join(data_dir, "groups.json")) as f:
            self.groups = json.load(f)
        self.width = width
        self.height = height
        self._lock = threading.RLock()
        self._records = {}
        self._reservations = {}
        self._events = {}
        self._stream_handles = {}
        self._stream_locks = {}
        self._jobs = queue.Queue()
        self._next_id = 1
        self._worker = threading.Thread(
            target=self._worker_loop, name="camera-worker", daemon=True
        )
        self._worker.start()

    def _read_samples(self, camera, start, end):
        if camera not in self._stream_handles:
            self._stream_handles[camera] = open(
                os.path.join(self.data_dir, f"stream_ch{camera}.i16"),
                "rb", buffering=1 << 16,
            )
            # independent lock per handle: concurrent seeks must not share a
            # file position between request threads
            self._stream_locks[camera] = threading.Lock()
        with self._stream_locks[camera]:
            handle = self._stream_handles[camera]
            handle.seek(start * 2)
            raw = handle.read((end - start) * 2)
        return array.array("h", raw)

    def _build_record(self, camera, knock, half_width):
        key = (camera, knock, half_width)
        cached = self._records.get(key)
        if cached is not None:
            return cached
        ref_index = self.groups[knock]["ref_index"]
        start, end = plan_window(ref_index, half_width, self.total_samples)
        samples = self._read_samples(camera, start, end)
        seed = (camera * 1_000_003 + knock * 97 + half_width) & 0xFFFFFFFF
        pixels = render_pixels(samples, self.width, self.height, seed)
        header = CAMERA_HEADER.pack(
            CAMERA_MAGIC, CAMERA_VERSION, camera, self.rate,
            self.width, self.height, knock, start, end, ref_index,
        )
        record = ExposureRecord(
            camera=camera, knock=knock, start=start, end=end,
            ref_index=ref_index, rate=self.rate, width=self.width,
            height=self.height, pixels=pixels,
            ticket=hashlib.sha256(header + pixels).hexdigest(),
        )
        with self._lock:
            return self._records.setdefault(key, record)

    def _worker_loop(self):
        while True:
            rid = self._jobs.get()
            try:
                info = self._reservations[rid]
                record = self._build_record(
                    info["camera"], info["knock"], info["half_width"]
                )
                with self._lock:
                    info.update(
                        status="ready", ticket=record.ticket,
                        start=record.start, end=record.end,
                    )
            except Exception as exc:  # surfaced through the reservation itself
                with self._lock:
                    info.update(status="failed", error=str(exc))
            finally:
                self._events[rid].set()
                self._jobs.task_done()

    def reserve(self, camera, knock, half_width, owner=""):
        if not isinstance(camera, int) or not 0 <= camera < CHANNEL_COUNT:
            raise ValueError(f"camera must be 0..{CHANNEL_COUNT - 1}")
        if not isinstance(knock, int) or not 0 <= knock < len(self.groups):
            raise ValueError(f"knock must be 0..{len(self.groups) - 1}")
        if not isinstance(half_width, int) or half_width <= 0:
            raise ValueError("half_width must be a positive integer")
        with self._lock:
            if owner:
                for info in self._reservations.values():
                    if (info["owner"] == owner
                            and info["camera"] == camera
                            and info["knock"] == knock
                            and info["half_width"] == half_width):
                        return dict(info)
            rid = self._next_id
            self._next_id += 1
            info = {
                "id": rid,
                "owner": owner,
                "camera": camera,
                "knock": knock,
                "half_width": half_width,
                "ref_index": self.groups[knock]["ref_index"],
                "status": "queued",
                "ticket": None,
                "start": None,
                "end": None,
            }
            self._reservations[rid] = info
            self._events[rid] = threading.Event()
        self._jobs.put(rid)
        return dict(info)

    def poll(self, rid):
        with self._lock:
            info = self._reservations.get(rid)
            return dict(info) if info is not None else None

    def wait(self, rid, timeout=None):
        with self._lock:
            event = self._events.get(rid)
        if event is None:
            return None
        event.wait(timeout)
        return self.poll(rid)

    def claim(self, rid):
        with self._lock:
            info = self._reservations.get(rid)
            if info is None or info["status"] != "ready":
                return None
            key = (info["camera"], info["knock"], info["half_width"])
            return self._records[key]

    def join(self):
        self._jobs.join()
