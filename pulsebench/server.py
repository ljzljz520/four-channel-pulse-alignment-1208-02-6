"""Read-only HTTP API + static UI for the timing-comparison bench."""
import argparse
import json
import os
import struct
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .camera import CameraStore
from .format import CHANNEL_COUNT, EVENT, PACKET, SAMPLE_RATE, index_to_ns

UI_DIR = os.path.join(os.path.dirname(__file__), "ui")


class BenchHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, data_dir=None, store=None, **kwargs):
        self.data_dir = data_dir
        self.store = store
        super().__init__(*args, directory=UI_DIR, **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _load_indexes(self, name, fmt):
        result = []
        size = struct.calcsize(fmt)
        for ch in range(CHANNEL_COUNT):
            with open(os.path.join(self.data_dir, f"{name}_ch{ch}.bin"), "rb") as f:
                raw = f.read()
            result.append(
                [struct.unpack_from(fmt, raw, off)[0] for off in range(0, len(raw), size)]
            )
        return result

    def do_GET(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return super().do_GET()
        qs = parse_qs(parsed.query)
        try:
            if parsed.path == "/api/meta":
                with open(os.path.join(self.data_dir, "meta.json")) as f:
                    return self._json(json.load(f))
            if parsed.path == "/api/groups":
                with open(os.path.join(self.data_dir, "groups.json")) as f:
                    return self._json(json.load(f))
            if parsed.path == "/api/events":
                return self._json(self._load_indexes("events", EVENT.format))
            if parsed.path == "/api/packets":
                packets = []
                for ch in range(CHANNEL_COUNT):
                    with open(os.path.join(self.data_dir, f"packets_ch{ch}.bin"), "rb") as f:
                        raw = f.read()
                    packets.append(
                        [list(PACKET.unpack_from(raw, off))
                         for off in range(0, len(raw), PACKET.size)]
                    )
                return self._json(packets)
            if parsed.path == "/api/wave":
                return self._handle_wave(qs)
            if parsed.path == "/api/camera/poll":
                return self._handle_poll(qs)
            if parsed.path == "/api/camera/claim":
                return self._handle_claim(qs)
            if parsed.path == "/api/camera/frame":
                return self._handle_frame(qs)
            self._json({"error": "unknown endpoint"}, 404)
        except FileNotFoundError as exc:
            self._json({"error": str(exc)}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/camera/reserve":
            return self._json({"error": "unknown endpoint"}, 404)
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            info = self.store.reserve(
                int(payload["camera"]),
                int(payload["knock"]),
                int(payload["half_width"]),
                str(payload.get("owner", "")),
            )
            return self._json(info)
        except (KeyError, TypeError, ValueError) as exc:
            return self._json({"error": str(exc)}, 400)

    def _handle_poll(self, qs):
        info = self.store.poll(int(qs.get("id", ["0"])[0]))
        if info is None:
            return self._json({"error": "unknown reservation"}, 404)
        return self._json(info)

    def _handle_claim(self, qs):
        record = self.store.claim(int(qs.get("id", ["0"])[0]))
        if record is None:
            return self._json({"error": "reservation not ready"}, 404)
        return self._json(record.to_json())

    def _handle_frame(self, qs):
        record = self.store.claim(int(qs.get("id", ["0"])[0]))
        if record is None:
            return self._json({"error": "reservation not ready"}, 404)
        body = record.frame()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_wave(self, qs):
        ch = int(qs.get("ch", [0])[0])
        if not 0 <= ch < CHANNEL_COUNT:
            return self._json({"error": f"channel must be 0..{CHANNEL_COUNT - 1}"}, 400)
        start = int(qs.get("start", [0])[0])
        end = int(qs.get("end", [0])[0])
        max_points = int(qs.get("max_points", [4000])[0])
        with open(os.path.join(self.data_dir, "meta.json")) as f:
            n = json.load(f)["samples_per_channel"]
        start = max(0, start)
        end = min(n, end)
        count = end - start
        if count <= 0:
            return self._json({"error": "empty range"}, 400)
        step = max(1, (count + max_points - 1) // max_points)
        values = []
        # read the range in bounded chunks and decimate by absolute index, so a
        # full-recording request never materializes every sample as a Python
        # int at once (keeps the server inside the resident-memory budget)
        chunk = 1 << 16
        path = os.path.join(self.data_dir, f"stream_ch{ch}.i16")
        with open(path, "rb") as f:
            f.seek(start * 2)
            absolute = start
            remaining = count
            while remaining:
                take = min(chunk, remaining)
                vals = struct.unpack(f"<{take}h", f.read(take * 2))
                first_kept = (step - (absolute % step)) % step
                values.extend(vals[first_kept::step])
                absolute += take
                remaining -= take
        return self._json(
            {
                "ch": ch,
                "start": start,
                "end": end,
                "step": step,
                "rate": SAMPLE_RATE,
                "t0_ns": index_to_ns(start),
                "values": values,
            }
        )


def serve(data_dir, host, port):
    store = CameraStore(data_dir)
    handler = lambda *args, **kwargs: BenchHandler(
        *args, data_dir=data_dir, store=store, **kwargs
    )
    httpd = ThreadingHTTPServer((host, port), handler)
    print(f"bench UI on http://{host}:{port}/ (data: {data_dir})")
    httpd.serve_forever()


def main():
    p = argparse.ArgumentParser(description="Serve timing-comparison bench")
    p.add_argument("--data", default="/workspace/pulse-data/run")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8077)
    args = p.parse_args()
    serve(args.data, args.host, args.port)


if __name__ == "__main__":
    main()
