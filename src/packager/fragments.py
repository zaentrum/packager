"""How long the segments of a video rendition are, as a player shows them.

shaka-packager gives a segment the sum of its samples' durations: its length in
decode times. Where the pictures come at uneven times and are decoded out of
their order, the times to decode at fall behind those to show at, by the whole
of a gap between two pictures: the playlist then adds up to less than its
segments hold (33 s of 39 s). Players take a title's length from the playlist,
and find a place in it by its durations, so those are written again from the
segments' own times. The segments are read, never written."""

from __future__ import annotations

import math
import struct
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

from . import hls

# What shaka's durations may be off before they are written again: less than
# any rendition may lack of its source (_SHORT_SECONDS).
_OFF_SECONDS = 0.5
# The I-frame playlist a video playlist has beside it.
IFRAMES = "iframes.m3u8"


def _children(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """Each box of data[start:end]: its type, and where its content starts and
    ends."""
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        head = 8
        if size == 1:
            size, head = struct.unpack_from(">Q", data, start + 8)[0], 16
        if size < head:
            return
        yield kind, start + head, start + size
        start += size


def _within(data: bytes, *path: bytes) -> list[tuple[int, int]]:
    """Where the content of each box at `path` starts and ends."""
    spans = [(0, len(data))]
    for name in path:
        spans = [(a, b) for start, end in spans for kind, a, b in _children(data, start, end)
                 if kind == name]
    return spans


def _fragments(file: BinaryIO) -> Iterator[bytes]:
    """The movie fragments of a segment, their media data passed over."""
    while len(head := file.read(8)) == 8:
        size, kind = struct.unpack(">I4s", head)
        read = 8
        if size == 1:
            head += file.read(8)
            size, read = struct.unpack_from(">Q", head, 8)[0], 16
        if size < read:
            return
        if kind == b"moof":
            yield head + file.read(size - read)
        else:
            file.seek(size - read, 1)


def _samples(fragment: bytes, duration: int) -> Iterator[tuple[int, int, int]]:
    """Each sample of a fragment, in the track's units: the time to decode it
    at, how long after that it is shown, and how long it lasts as decoded;
    `duration` is the one its init section gives a sample."""
    for start, end in _within(fragment, b"moof", b"traf"):
        at, each = 0, duration
        for kind, a, _ in _children(fragment, start, end):
            version, flags = fragment[a], int.from_bytes(fragment[a + 1:a + 4], "big")
            if kind == b"tfhd" and flags & 0x08:
                skip = (8 if flags & 0x01 else 0) + (4 if flags & 0x02 else 0)
                each = struct.unpack_from(">I", fragment, a + 8 + skip)[0]
            elif kind == b"tfdt":
                at = struct.unpack_from(">Q" if version else ">I", fragment, a + 4)[0]
            elif kind == b"trun":
                count = struct.unpack_from(">I", fragment, a + 4)[0]
                p = a + 8 + (4 if flags & 0x001 else 0) + (4 if flags & 0x004 else 0)
                for _ in range(count):
                    lasts, offset = each, 0
                    if flags & 0x100:
                        lasts, p = struct.unpack_from(">I", fragment, p)[0], p + 4
                    p += (4 if flags & 0x200 else 0) + (4 if flags & 0x400 else 0)
                    if flags & 0x800:
                        offset = struct.unpack_from(">i" if version else ">I", fragment, p)[0]
                        p += 4
                    yield at, offset, lasts
                    at += lasts


def _hidden(init: bytes) -> int:
    """Until when, in the track's units, the edit list shows nothing of what
    the segments hold (what a copy of an edit-listed MP4 carries): the media
    time of its first edit that shows something."""
    for start, _ in _within(init, b"moov", b"trak", b"edts", b"elst"):
        row, time = (20, ">q") if init[start] else (12, ">i")
        for n in range(struct.unpack_from(">I", init, start + 4)[0]):
            media = struct.unpack_from(time, init, start + 8 + n * row + (row - 4) // 2)[0]
            if media >= 0:
                return media
    return 0


def _times(playlist: Path, ticks: float = 0.0) -> list[tuple[float, float]]:
    """When each segment a playlist lists starts and ends being shown, in
    seconds; empty where one says nothing. A sample that lasts `ticks` seconds
    or less is no picture's length."""
    init_name, *names = hls.playlist_uris(playlist.read_text())
    init = (playlist.parent / init_name).read_bytes()
    header = _within(init, b"moov", b"trak", b"mdia", b"mdhd")
    if not header:
        return []
    at = header[0][0]
    scale = struct.unpack_from(">I", init, at + (20 if init[at] else 12))[0]
    trex = _within(init, b"moov", b"mvex", b"trex")
    duration = struct.unpack_from(">I", init, trex[0][0] + 12)[0] if trex else 0
    spans: list[tuple[int, int, int]] = []   # first shown, last shown, decoded to
    lengths: list[int] = []
    for name in names:
        with (playlist.parent / name).open("rb") as segment:
            samples = [s for fragment in _fragments(segment) for s in _samples(fragment, duration)]
        if not samples or not scale:
            return []
        shown = [at + offset for at, offset, _ in samples]
        spans.append((min(shown), max(shown), max(at + d for at, _, d in samples)))
        lengths += [d for _, _, d in samples if d > ticks * scale]
    # A sample's duration is the step to the next one decoded, not how long
    # its picture shows: the latest picture shows for one picture's length,
    # the rendition's shortest; where decoding ends later, until then.
    hidden = _hidden(init)
    picture = min(lengths, default=0)
    return [(max(first, hidden) / scale, max(last + picture, end, hidden) / scale)
            for first, last, end in spans]


def retime(playlist: Path, *, ticks: float = 0.0) -> bool:
    """Write the durations of a video rendition's playlist again from when its
    segments are shown, where shaka's are off by more than _OFF_SECONDS: each
    segment lasts to the start of the next, the last to its own end. So the
    durations before a segment add up to where it is shown, which is how a
    player finds a place. Kept as they are where the segments' times do not
    rise. True where the playlist was written."""
    lines = playlist.read_text().splitlines()
    at = [i for i, line in enumerate(lines) if line.startswith("#EXTINF:")]
    times = _times(playlist, ticks)
    if not at or len(at) != len(times):
        return False
    starts = [start for start, _ in times] + [times[-1][1]]
    lasts = [b - a for a, b in pairwise(starts)]
    if min(lasts) <= 0:
        return False
    said, off = 0.0, 0.0
    for i, start in zip(at, starts, strict=False):
        off = max(off, abs(said - (start - starts[0])))
        said += float(lines[i].split(":", 1)[1].split(",", 1)[0])
    if max(off, abs(said - (starts[-1] - starts[0]))) <= _OFF_SECONDS:
        return False
    _write(playlist, lines, lasts)
    _retime_key_pictures(playlist.with_name(IFRAMES), playlist, lasts)
    return True


def _write(playlist: Path, lines: list[str], lasts: list[float]) -> None:
    """A playlist's lines with these durations, in their order."""
    at = [i for i, line in enumerate(lines) if line.startswith("#EXTINF:")]
    for i, seconds in zip(at, lasts, strict=True):
        lines[i] = f"#EXTINF:{seconds:.3f},"
    # No segment may be longer than the target duration says (RFC 8216).
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-TARGETDURATION:"):
            target = max(int(line.split(":", 1)[1]), math.ceil(max(lasts) - 0.001))
            lines[i] = f"#EXT-X-TARGETDURATION:{target}"
    playlist.write_text("\n".join(lines) + "\n")


def _retime_key_pictures(iframes: Path, playlist: Path, lasts: list[float]) -> None:
    """Give the I-frame playlist beside a video playlist the same durations:
    shaka lists one key picture for each segment, the one it begins with, and
    a player takes it to last as long as the segment. One that lists anything
    else is left as it is."""
    try:
        lines = iframes.read_text().splitlines()
    except FileNotFoundError:
        return
    if _listed_files(lines) == _listed_files(playlist.read_text().splitlines()):
        _write(iframes, lines, lasts)


def _listed_files(lines: list[str]) -> list[str]:
    return [line for line in lines if line and not line.startswith("#")]
