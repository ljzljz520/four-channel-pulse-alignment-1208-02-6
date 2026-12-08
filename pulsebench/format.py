"""Shared binary format and constants for the four-channel pulse bench.

Recording container (one .rec file):
  magic 4 bytes "PRC1", uint16 version, uint16 channel_count,
  uint32 sample_rate, uint64 samples_per_channel, uint64 pulse_half_width
  then channel_count blocks, each samples_per_channel little-endian int16.

Per-channel live stream file: raw little-endian int16 samples, one block per
channel, indexed directly by sample index (original time = index / rate).

Per-channel event file: "<I" uint32 sample indices of detected knocks.
Per-channel packet file: "<IQ" records (first sample index, sample count).
"""
import struct

MAGIC = b"PRC1"
VERSION = 1
CHANNEL_COUNT = 4
SAMPLE_RATE = 10_000
DT_NS = 1_000_000_000 // SAMPLE_RATE  # 100 microseconds per sample

# Alternating packet sizes ("long packet" / "short packet"), in samples.
LONG_PACKET = 2_000
SHORT_PACKET = 200
MAX_PAUSE_MS = 200

# Detection: rising threshold with hysteresis and a short refractory window.
THRESHOLD_HIGH = 2_500
THRESHOLD_LOW = 900
REFRACTORY_SAMPLES = 5

# Knocks on different channels belonging to one physical hit differ by at
# most one sample period (one index).
ALIGN_TOLERANCE = 1

HEADER = struct.Struct("<4sHHQQQ")
EVENT = struct.Struct("<I")
PACKET = struct.Struct("<IQ")


def index_to_ns(index: int) -> int:
    return index * DT_NS
