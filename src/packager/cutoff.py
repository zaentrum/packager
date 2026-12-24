"""Whether a file ends before its container says it does.

A file that lost its end still says in its head how long its parts are: an MP4
of its media data, a Matroska file of its Segment, an AVI of its movie list.
Its streams may all seem long enough, a held picture being stored early, or may
lack less than any rendition may; the bytes that are not there say it all the
same. A few heads are read, never the media: unbuffered, since a buffer takes
the size the storage suggests, and one of a megabyte reads a file of many
fragments whole."""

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
# A RIFF size that was never written: a writer that could not go back.
_UNWRITTEN = frozenset({0, 0xFFFFFFFF})


def missing_bytes(path: Path) -> int:
    """By how many bytes the file's media ends after the file does, as its
    container says; 0 where it does not, or where it says nothing of it (a
    container that is none of these, or a size its writer could not go back
    and write)."""
    with path.open("rb", buffering=0) as f:
        size = f.seek(0, 2)
        f.seek(0)
        head = _take(f, 12)
        if head[:4] == _EBML:
            return _matroska(f, size) or 0
        if head[4:8] in _MP4_FIRST:
            return _mp4(f, size)
        if head[:4] == b"RIFF" and head[8:] == b"AVI ":
            return _avi(f, size)
    return 0


def whole_segment(path: Path) -> bool:
    """Whether the file is a Matroska file that says how long its Segment is,
    and holds all of it."""
    with path.open("rb", buffering=0) as f:
        size = f.seek(0, 2)
        f.seek(0)
        return _take(f, 4) == _EBML and _matroska(f, size) == 0


def _take(f: BinaryIO, count: int) -> bytes:
    """The next `count` bytes, fewer only where the file ends: an unbuffered
    read may give less than it was asked for."""
    data = f.read(count)
    while len(data) < count and (more := f.read(count - len(data))):
        data += more
    return data


def _mp4(f: BinaryIO, size: int) -> int:
    at = 0
    while at + 8 <= size:
        f.seek(at)
        head = _take(f, 16)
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


def _avi(f: BinaryIO, size: int) -> int:
    """An AVI is one RIFF list, or with OpenDML several ('AVI ', then 'AVIX'),
    each with its media in a `movi` list. Only those lists are judged: a
    RIFF's own size is wrong in files that lack nothing."""
    at = 0
    while at + 12 <= size:
        f.seek(at)
        kind, length, form = struct.unpack("<4sI4s", _take(f, 12))
        if kind == b"RIFF":     # look inside it
            at += 12
            continue
        if kind == b"\0\0\0\0":         # no chunk: room that was never filled
            return 0
        if kind == b"LIST" and form == b"movi":
            if length in _UNWRITTEN:
                return 0
            if at + 8 + length > size:
                return at + 8 + length - size
        at += 8 + length + (length & 1)
    return 0


def _vint(f: BinaryIO) -> tuple[int, int] | None:
    """An EBML number at the file's place: its value without the marker bit,
    and how many bytes it takes."""
    first = _take(f, 1)
    if not first or not first[0]:
        return None
    width = 9 - first[0].bit_length()
    rest = _take(f, width - 1)
    if len(rest) != width - 1:
        return None
    return int.from_bytes(bytes([first[0] & (0xFF >> width)]) + rest, "big"), width


def _matroska(f: BinaryIO, size: int) -> int | None:
    """By how many bytes the Segment ends after the file does; None where no
    Segment says how long it is."""
    f.seek(0)
    for _ in range(_HEADS):
        marker = _take(f, 1)
        if not marker or not marker[0]:
            break
        ident = marker + _take(f, 8 - marker[0].bit_length())
        read = _vint(f)
        if read is None:
            break
        length, width = read
        if length == (1 << 7 * width) - 1:      # unknown: nothing is said
            break
        if ident == _SEGMENT:
            return max(0, f.tell() + length - size)
        f.seek(length, 1)
    return None
