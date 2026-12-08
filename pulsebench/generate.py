"""Synthesize a four-channel synchronized knock recording.

The recording plays the role of the supplied capture: every physical knock
appears on all four channels within one sample period. A small number of
deliberately adjacent knock pairs are included so the bench can prove that two
real hits close in time stay distinguishable.
"""
import argparse
import array
import json
import math
import os
import random

from .detection import Detector
from .format import (
    CHANNEL_COUNT,
    HEADER,
    MAGIC,
    SAMPLE_RATE,
    VERSION,
)

try:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop  # stdlib through Python 3.11, fast C-level sample scaling
except ImportError:  # pragma: no cover
    audioop = None

HALF_WIDTH = 3
AMPLITUDE = 16_000
NOISE_DIVISOR = 64  # full-range int16 scaled down stays under the low threshold


def gaussian_pulse(amp: int, half_width: int):
    values = []
    sigma = half_width / 2.0
    for k in range(-half_width, half_width + 1):
        values.append(int(amp * math.exp(-(k * k) / (2 * sigma * sigma))))
    return values


def plan_knocks(n: int, span: int, adj_pairs: int, rng: random.Random):
    """Nominal knock indices with natural spacing plus a few adjacent pairs."""
    indices = []
    start = SAMPLE_RATE  # leave a quiet first second
    limit = span - SAMPLE_RATE
    pair_after = {
        start + (limit - start) * k // (adj_pairs + 1)
        for k in range(1, adj_pairs + 1)
    } if adj_pairs else set()

    cursor = start
    i = 0
    while i < n and cursor < limit:
        indices.append(cursor)
        if pair_after:
            next_pair = min(pair_after)
            if cursor >= next_pair:
                cursor += rng.randint(25, 60)  # adjacent real hit, 2.5-6 ms later
                if cursor < limit:
                    indices.append(cursor)
                pair_after.discard(next_pair)
        gap = int(SAMPLE_RATE * rng.uniform(0.3, 8.0))
        cursor += max(gap, 80)
        i += 1
    return indices


def noisy_block(n: int, rng: random.Random):
    raw = array.array("h")
    raw.frombytes(os.urandom(n * 2))
    if audioop is not None:
        block = array.array("h")
        block.frombytes(audioop.mul(raw.tobytes(), 2, 1.0 / NOISE_DIVISOR))
        return block
    return array.array("h", (v // NOISE_DIVISOR for v in raw))  # slow fallback


def generate(out_dir: str, seconds: int, knocks: int, adj_pairs: int, seed: int):
    os.makedirs(out_dir, exist_ok=True)
    rng = random.Random(seed)
    n = seconds * SAMPLE_RATE
    nominal_list = plan_knocks(knocks, n, adj_pairs, rng)

    channels = [noisy_block(n, rng) for _ in range(CHANNEL_COUNT)]
    # truth is produced by the same detector used at ingestion time
    truth_detectors = [Detector() for _ in range(CHANNEL_COUNT)]
    truth = []
    for nominal in nominal_list:
        per_channel = []
        for ch in range(CHANNEL_COUNT):
            # all four channels share the nominal instant; independent noise
            # plus identical detector state gives at most one sample of edge
            # jitter, matching the one-sample-period alignment budget
            center = nominal
            amp = AMPLITUDE + rng.randint(-2_000, 2_000)
            pulse = gaussian_pulse(amp, HALF_WIDTH)
            for k, value in enumerate(pulse):
                pos = center - HALF_WIDTH + k
                channels[ch][pos] += value
            edges = []
            truth_detectors[ch].scan(
                channels[ch][max(0, center - HALF_WIDTH - 4):center + HALF_WIDTH + 5],
                max(0, center - HALF_WIDTH - 4),
                edges,
            )
            if not edges:
                raise RuntimeError("synthesized pulse failed to cross threshold")
            per_channel.append({"index": edges[0], "amplitude": amp})
        truth.append({"nominal": nominal, "channels": per_channel})

    rec_path = os.path.join(out_dir, "recording.rec")
    with open(rec_path, "wb") as f:
        f.write(
            HEADER.pack(
                MAGIC,
                VERSION,
                CHANNEL_COUNT,
                SAMPLE_RATE,
                n,
                HALF_WIDTH,
            )
        )
        for block in channels:
            f.write(block.tobytes())

    with open(os.path.join(out_dir, "truth.json"), "w") as f:
        json.dump(
            {
                "sample_rate": SAMPLE_RATE,
                "samples_per_channel": n,
                "seconds": seconds,
                "knocks": truth,
            },
            f,
        )
    print(
        f"wrote {rec_path} ({CHANNEL_COUNT}x{n} samples, "
        f"{os.path.getsize(rec_path) / 1e6:.1f} MiB), {len(truth)} knocks"
    )


def main():
    p = argparse.ArgumentParser(description="Synthesize four-channel recording")
    p.add_argument("--out", default="/workspace/pulse-data")
    p.add_argument("--seconds", type=int, default=900)
    p.add_argument("--knocks", type=int, default=140)
    p.add_argument("--adj-pairs", type=int, default=3)
    p.add_argument("--seed", type=int, default=20261208)
    args = p.parse_args()
    generate(args.out, args.seconds, args.knocks, args.adj_pairs, args.seed)


if __name__ == "__main__":
    main()
