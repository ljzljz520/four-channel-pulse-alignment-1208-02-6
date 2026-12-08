"""Merge per-channel knock events into physical-hit groups.

A physical hit spans four channels with per-channel indices differing by at
most one sample period. The earliest ungrouped event opens a fixed window of
ALIGN_TOLERANCE samples. All channels are checked against that same immutable
window, so neither late-arriving channels nor an adjacent real knock can shift
or extend it: an adjacent knock always opens its own window.
"""
from .format import ALIGN_TOLERANCE, CHANNEL_COUNT


def align_channels(channel_events, min_support=CHANNEL_COUNT):
    """channel_events: list of four sorted uint32 lists.

    Returns a list of groups:
      {"id", "ref_index", "spread", "channels": {ch: index}}
    """
    cursors = [0] * len(channel_events)
    groups = []

    def current(ch):
        pos = cursors[ch]
        events = channel_events[ch]
        return events[pos] if pos < len(events) else None

    while True:
        heads = [(current(ch), ch) for ch in range(len(channel_events))]
        heads = [pair for pair in heads if pair[0] is not None]
        if not heads:
            break
        window_start, _ = min(heads)
        window_end = window_start + ALIGN_TOLERANCE

        bucket = {}
        for ch in range(len(channel_events)):
            index = current(ch)
            if index is not None and index <= window_end:
                # head is within or below the window; group it if inside
                if index >= window_start:
                    bucket[ch] = index
                cursors[ch] += 1

        if len(bucket) >= min_support:
            indices = list(bucket.values())
            groups.append(
                {
                    "id": len(groups),
                    "ref_index": min(indices),
                    "spread": max(indices) - min(indices),
                    "channels": dict(sorted(bucket.items())),
                }
            )
        # buckets below min_support are noise edges and are discarded; their
        # cursors already moved past them so the next window opens cleanly
    return groups
