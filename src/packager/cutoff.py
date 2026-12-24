"""Whether a file ends before its container says it does.

A file that lost its end still says in its head how long its parts are: an MP4
of its media data, a Matroska file of its Segment. Its streams may all seem
long enough, a held picture being stored early, or may lack less than any
rendition may; the bytes that are not there say it all the same. A few heads
are read, never the media."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO

_EBML = b"\x1a\x45\xdf\xa3"
_SEGMENT = b"\x18\x53\x80\x67"
# The top-level boxes an MP4 begins with.
_MP4_FIRST = frozenset({b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})
# Those a file that ends inside them lacks some of its media with.
_MP4_MEDIA = frozenset({b"mdat", b"moof"})
# Elements looked at before the Segment (padding may stand there).
_HEADS = 16


def missing_bytes(path: Path) -> int:
    """By how many bytes the file's media ends after the file does, as its
    container says; 0 where it does not, or where it says nothing of it (a
    container that is neither, a Segment of unknown size, as a writer that
    could not go back leaves it)."""
    with path.open("rb") as f:
        size = f.seek(0, 2)
        f.seek(0)
        head = f.read(8)
        if head[:4] == _EBML:
            return _matroska(f, size)
        if head[4:8] in _MP4_FIRST:
            return _mp4(f, size)
    return 0


def _mp4(f: BinaryIO, size: int) -> int:
    at = 0
    while at + 8 <= size:
        f.seek(at)
        head = f.read(16)
        length, kind = struct.unpack_from(">I4s", head)
        least = 8
        if length == 1 and len(head) == 16:
            length, least = struct.unpack_from(">Q", head, 8)[0], 16
        if length < least:      # 0: to the end of the file, whatever it holds
            return 0
        if at + length > size:
            return at + length - size if kind in _MP4_MEDIA else 0
        at += length
    return 0


def _vint(f: BinaryIO) -> tuple[int, int] | None:
    """An EBML number at the file's place: its value without the marker bit,
    and how many bytes it takes."""
    first = f.read(1)
    if not first or not first[0]:
        return None
    width = 9 - first[0].bit_length()
    rest = f.read(width - 1)
    if len(rest) != width - 1:
        return None
    return int.from_bytes(bytes([first[0] & (0xFF >> width)]) + rest, "big"), width


def _matroska(f: BinaryIO, size: int) -> int:
    f.seek(0)
    for _ in range(_HEADS):
        marker = f.read(1)
        if not marker or not marker[0]:
            break
        ident = marker + f.read(8 - marker[0].bit_length())
        read = _vint(f)
        if read is None:
            break
        length, width = read
        if length == (1 << 7 * width) - 1:      # unknown: nothing is said
            break
        if ident == _SEGMENT:
            return max(0, f.tell() + length - size)
        f.seek(length, 1)
    return 0
