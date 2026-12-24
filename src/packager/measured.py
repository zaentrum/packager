"""What a package holds, measured in the package's own files: when each
rendition starts, how many pictures a video rendition shows, how many lines a
subtitle has and how many of them show nothing.

The deletion gate holds these numbers to what the original has (record logic
20 of the schemas repository, "What a package says of itself" in its README
defines each of them), so a wrong one could let an original go that is still
needed. Each is therefore read strictly from the files as they were written,
never from the source, its probe or what an encoder was asked for, and one
that can't be told for certain is left out: a number is never 0 or a guess
for "not known". Unreadable says why, and the callers log it.

Read of a segment are its boxes, not its media data, but for the first packet
of a sound: what an encoder put in front of the sound is no box's to say
(_stereo_priming)."""

from __future__ import annotations

import html
import re
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any, BinaryIO

import structlog

from . import libv2_records as rec

log = structlog.get_logger(__name__)

# How a file is read whole.
Read = Callable[[Path], bytes]

# What ffmpeg's encoders put in front of a sound, in samples: its AAC-LC, and
# its AC-3 and E-AC-3.
AAC_PRIMING = 1024
SURROUND_PRIMING = 256
# How a surround rendition was made (its manifest entry's mode).
COPY, ENCODE = "copy", "encode"
# What the first packet of ffmpeg's AAC encoder holds, in a fill element: its
# library's name and version.
_AAC_IDENT = re.compile(rb"Lavc[0-9]+\.[0-9]+\.[0-9]+")
# A second of the packager's copy of a cut MP4 has at least this many ticks.
_CUT_CLOCK = 90000
# Of a segment only the boxes' heads and a fragment's list are read, with this
# buffer: one as large as a file system's blocks may read nearly all of it.
_BUFFER = 4096
# The flag of a sample that can't be decoded from (sample_is_non_sync_sample).
_NOT_A_KEY = 0x10000
# What is not white space and shows nothing by itself: control characters and
# those Unicode names Default_Ignorable_Code_Point, such as a zero-width space,
# a direction mark or a soft hyphen.
_SHOWS_NOTHING = re.compile(
    "[\x00-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
    "\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8"
    "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]")
# No init section or movie fragment of a package is larger; one that says so
# is damaged.
_MOST_BYTES = 64 << 20


class Unreadable(ValueError):
    """A number can't be told from the package's files, and why."""


# ---------------------------------------------------------------- MP4 boxes

@dataclass(frozen=True)
class _Track:
    """What an init section says of its one track: its id, its time scale,
    how long a sample lasts and how large it is where a fragment doesn't say
    (`lasts`, `size`), the media time its edit list starts at (`media`, None
    without an edit list), how long nothing is shown before (`empty`,
    seconds), a sound's sampling rate, and a sample's flags where a fragment
    doesn't say."""
    id: int
    scale: int
    lasts: int
    size: int
    media: int | None
    empty: Fraction
    rate: int | None
    flags: int


@dataclass(frozen=True)
class _Sample:
    at: int        # when it is shown, in the track's units, before the edit
    lasts: int
    place: int     # which segment of the playlist holds it


def _boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterator[
        tuple[bytes, int, int]]:
    """Each box of data[start:end]: its type and where its content starts and
    ends. They fill it to the last byte, or it can't be read."""
    end = len(data) if end is None else end
    while start < end:
        if start + 8 > end:
            raise Unreadable("a box is cut short")
        size, kind = struct.unpack_from(">I4s", data, start)
        head = 8
        if size == 1 and start + 16 <= end:
            size, head = struct.unpack_from(">Q", data, start + 8)[0], 16
        if size < head or start + size > end:
            raise Unreadable(f"the box {kind!r} doesn't fit into what holds it")
        yield kind, start + head, start + size
        start += size


def _of(data: bytes, span: tuple[int, int], kind: bytes) -> list[tuple[int, int]]:
    return [(a, b) for k, a, b in _boxes(data, *span) if k == kind]


def _one(data: bytes, span: tuple[int, int], *path: bytes) -> tuple[int, int]:
    """The one box at `path` in `span`."""
    for kind in path:
        found = _of(data, span, kind)
        if len(found) != 1:
            raise Unreadable(f"{len(found)} boxes {kind!r} where one belongs")
        span = found[0]
    return span


def _get(form: str, data: bytes, at: int, end: int) -> tuple[Any, ...]:
    if at + struct.calcsize(form) > end:
        raise Unreadable("a box ends before its last value")
    return struct.unpack_from(form, data, at)


def _scale(data: bytes, span: tuple[int, int]) -> int:
    """The time scale of an mvhd or an mdhd."""
    version, = _get(">B", data, *span)
    scale, = _get(">I", data, span[0] + (20 if version == 1 else 12), span[1])
    if version > 1 or not scale:
        raise Unreadable("a track without a time scale")
    return scale


def _edit(init: bytes, trak: tuple[int, int], movie_scale: int) -> tuple[int | None, Fraction]:
    """The media time the edit list starts at (None without one), and how long
    it shows nothing before: any empty edits, then one that plays all of the
    media at its own speed. Any other list is not one a packager's muxer
    writes, and what it shows isn't told here."""
    lists = [e for edts in _of(init, trak, b"edts") for e in _of(init, edts, b"elst")]
    if not lists:
        return None, Fraction(0)
    if len(lists) > 1:
        raise Unreadable("a track with two edit lists")
    a, b = lists[0]
    version, _, count = _get(">B3sI", init, a, b)
    form = ">Qqhh" if version == 1 else ">Iihh"
    if version > 1 or not count or a + 8 + count * struct.calcsize(form) != b:
        raise Unreadable("an edit list that can't be read")
    rows = [_get(form, init, a + 8 + n * struct.calcsize(form), b) for n in range(count)]
    *before, (lasts, media, whole, part) = rows
    if any(row[1] != -1 for row in before) or media < 0 or lasts or (whole, part) != (1, 0):
        raise Unreadable("an edit list with more in it than where the track starts")
    return media, sum((Fraction(row[0], movie_scale) for row in before), Fraction(0))


def _track(init: bytes) -> _Track:
    """The one track of an init section."""
    moov = _one(init, (0, len(init)), b"moov")
    trak = _one(init, moov, b"trak")
    a, b = _one(init, trak, b"tkhd")
    ident, = _get(">I", init, a + (20 if init[a] == 1 else 12), b)
    a, b = _one(init, moov, b"mvex", b"trex")
    of, _, lasts, size, flags = _get(">5I", init, a + 4, b)
    if of != ident:
        raise Unreadable("the defaults of another track")
    movie = _scale(init, _one(init, moov, b"mvhd"))
    media, empty = _edit(init, trak, movie)
    mdia = _one(init, trak, b"mdia")
    a, b = _one(init, mdia, b"hdlr")
    rate = None
    if _get(">8s4s", init, a, b)[1] == b"soun":
        a, b = _one(init, mdia, b"minf", b"stbl", b"stsd")
        entries = list(_boxes(init, a + 8, b))
        if len(entries) != 1:
            raise Unreadable("a sound of several codecs")
        rate = _get(">I", init, entries[0][1] + 24, entries[0][2])[0] >> 16
    return _Track(ident, _scale(init, _one(init, mdia, b"mdhd")), lasts, size, media, empty, rate,
                  flags)


def _traf(moof: bytes, track: _Track) -> tuple[int, list[tuple[int, int, int]], int | None, bool]:
    """A movie fragment's samples: the time to decode the first at, each
    one's (length, composition offset, bytes), where the first one's data
    starts, from the fragment's first byte (None where it doesn't say), and
    whether the first one is marked to be decoded from (a key picture)."""
    traf = _one(moof, _one(moof, (0, len(moof)), b"moof"), b"traf")
    a, b = _one(moof, traf, b"tfhd")
    flags, of = _get(">II", moof, a, b)
    at, lasts, size, marked = a + 8, track.lasts, track.size, track.flags
    if of != track.id or flags & 0x01:
        raise Unreadable("a fragment of another track, or of another place")
    if flags & 0x02:
        at += 4
    if flags & 0x08:
        lasts, at = _get(">I", moof, at, b)[0], at + 4
    if flags & 0x10:
        size, at = _get(">I", moof, at, b)[0], at + 4
    if flags & 0x20:
        marked, at = _get(">I", moof, at, b)[0], at + 4
    a, b = _one(moof, traf, b"tfdt")
    base, = _get(">Q" if moof[a] == 1 else ">I", moof, a + 4, b)
    samples: list[tuple[int, int, int]] = []
    data, first_marked = None, marked
    for a, b in _of(moof, traf, b"trun"):
        head, count = _get(">II", moof, a, b)
        version, flags = head >> 24, head & 0xFFFFFF
        at = a + 8
        if flags & 0x001:
            first, at = _get(">i", moof, at, b)[0], at + 4
            data = first if data is None else data
        of_first = None
        if flags & 0x004:
            of_first, at = _get(">I", moof, at, b)[0], at + 4
        fields = [f for f in (0x100, 0x200, 0x400, 0x800) if flags & f]
        if at + 4 * len(fields) * count != b:
            raise Unreadable("a list of samples that isn't as long as it says")
        form = ">" + "".join("i" if f == 0x800 and version else "I" for f in fields)
        for _ in range(count):
            row = dict(zip(fields, struct.unpack_from(form, moof, at), strict=True))
            at += 4 * len(fields)
            if not samples:
                first_marked = row.get(0x400, marked) if of_first is None else of_first
            samples.append((row.get(0x100, lasts), row.get(0x800, 0), row.get(0x200, size)))
    return base, samples, data, not first_marked & _NOT_A_KEY


def _segment(file: BinaryIO, track: _Track) -> Iterator[tuple[int, list[tuple[int, int, int]],
                                                              bytes, bool]]:
    """Each fragment of a segment: the time to decode its first sample at, its
    samples (_traf), the first one's bytes where it is a sound's, and whether
    that one is a key picture. A fragment and the media data behind it, as long
    as its samples are, and nothing cut short. A sample without a byte is none
    a decoder gives anything of: it fails the read."""
    end = file.seek(0, 2)
    at = 0
    open_: tuple[int, list[tuple[int, int, int]], bool] | None = None
    while at < end:
        file.seek(at)
        head = file.read(16)
        if len(head) < 8:
            raise Unreadable("a segment is cut short")
        size, kind = struct.unpack_from(">I4s", head)
        skip = 8
        if size == 1 and len(head) == 16:
            size, skip = struct.unpack_from(">Q", head, 8)[0], 16
        if size < skip or at + size > end:
            raise Unreadable("a segment is cut short")
        if kind == b"moof":
            if open_ is not None or size > _MOST_BYTES:
                raise Unreadable("a fragment without its media data")
            file.seek(at)
            base, samples, data, key = _traf(file.read(size), track)
            if not samples or data not in (None, size + 8):
                raise Unreadable("a fragment whose samples lie elsewhere")
            if not all(n for _, _, n in samples):
                raise Unreadable("a sample without a byte")
            open_ = base, samples, key
        elif kind == b"mdat":
            if open_ is None or sum(s for _, _, s in open_[1]) != size - skip:
                raise Unreadable("media data that is not the samples' its fragment lists")
            first = b""
            if track.rate is not None:
                file.seek(at + skip)
                first = file.read(open_[1][0][2])
            yield open_[0], open_[1], first, open_[2]
            open_ = None
        elif kind not in (b"styp", b"sidx", b"emsg", b"prft", b"free"):
            raise Unreadable(f"the box {kind!r} in a segment")
        at += size
    if open_ is not None:
        raise Unreadable("a fragment without its media data")


# ---------------------------------------------------------------- renditions

def _listed(playlist: Path, read: Read) -> tuple[Path, list[Path]]:
    """The init section and the segments of a media playlist, whole files of
    its own folder in one run, from the beginning to its end."""
    lines = [x for x in read(playlist).decode().splitlines() if x.strip()]
    if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST":
        raise Unreadable("a playlist without a beginning or an end")
    inits: list[str] = []
    names: list[str] = []
    for line in lines[1:-1]:
        if not line.startswith("#"):
            names.append(line)
        elif m := re.fullmatch(r'#EXT-X-MAP:URI="([^"]*)"', line):
            if names:
                raise Unreadable("a playlist with a second init section")
            inits.append(m[1])
        elif not line.startswith("#EXTINF:") and (
                line == "#EXT-X-DISCONTINUITY" or not rec.PLAYLIST_LINE.fullmatch(line)):
            raise Unreadable(f"a playlist with the line {line[:60]!r}")
    if len(inits) != 1 or not names or len(set(names)) != len(names):
        raise Unreadable("a playlist without one init section and its segments")
    if any(not re.fullmatch(r"[^/\\:?#%]+", n) for n in [*inits, *names]):
        raise Unreadable("a playlist that names a file elsewhere")
    return playlist.parent / inits[0], [playlist.parent / n for n in names]


@dataclass(frozen=True)
class _Shown:
    """What a rendition's segments hold: its track, its samples in the order
    they are decoded, and the bytes of the first one, a sound's."""
    track: _Track
    samples: list[_Sample]
    first: bytes

    def hides(self, s: _Sample) -> bool:
        """Whether the edit list hides the whole of a sample: it ends where
        the edit begins, or before."""
        return self.track.media is not None and s.at + s.lasts <= self.track.media

    def ms(self, at: int) -> int:
        """A time of the track in whole milliseconds on the package's clock,
        rounded here and nowhere before."""
        media = self.track.media
        units = at if media is None else max(at - media, 0)
        return _whole((Fraction(units, self.track.scale) + self.track.empty) * 1000)


def _whole(value: Fraction) -> int:
    """The nearest whole number; a half goes away from 0."""
    half = Fraction(1, 2)
    return int(value + half) if value >= 0 else -int(half - value)


def _held(folder: Path, read: Read) -> _Shown:
    """Everything the playlist of a rendition's folder lists."""
    init, segments = _listed(folder / "playlist.m3u8", read)
    if init.stat().st_size > _MOST_BYTES:
        raise Unreadable("an init section larger than any is")
    track = _track(read(init))
    samples: list[_Sample] = []
    first, decoded = b"", None
    for n, path in enumerate(segments):
        held = len(samples)
        with path.open("rb", buffering=_BUFFER) as f:
            for base, listed, data, key in _segment(f, track):
                if track.rate is None and len(samples) == held and not key:
                    raise Unreadable(f"{path.name} doesn't begin with a key picture")
                if decoded is not None and base < decoded:
                    raise Unreadable(f"{path.name} begins before the one before it ends")
                first = first or data
                for lasts, offset, _size in listed:
                    samples.append(_Sample(base + offset, lasts, n))
                    base += lasts
                decoded = base
        if len(samples) == held:
            raise Unreadable(f"{path.name} holds nothing")
    return _Shown(track, samples, first)


def _start_of(shown: _Shown, samples: list[_Sample]) -> _Sample:
    """The first of `samples` that is shown: it lies in the first segment."""
    seen = min((s for s in samples if not shown.hides(s)), key=lambda s: s.at, default=None)
    if seen is None or seen.place != 0:
        raise Unreadable("its first segment shows nothing of it")
    return seen


def _from_before_a_cut(shown: _Shown, order: list[_Sample]) -> int:
    """How many pictures of a rendition, the first of `order` (as presented),
    are from before the cut of a cut MP4, which no edit list hides.

    The packager's copy of such a file leaves them a mark nothing else makes:
    the first picture and every other one of them is decoded for one single
    tick of a clock of 90000 a second or more, no other picture is, and all
    are presented before the others, in less than the time the shortest of
    those lasts. A rendition whose first picture is decoded for less than a
    millisecond and that isn't so throughout tells neither number."""
    scale = shown.track.scale
    if shown.samples[0].lasts * 1000 >= scale:
        return 0
    before = sum(s.lasts == 1 for s in shown.samples)
    cut = order[before:]
    # Where another picture is among the first ones, one of a tick is in `cut`, the shortest.
    if (scale < _CUT_CLOCK or not before or not cut or any(shown.hides(s) for s in order)
            or cut[0].at - order[0].at >= min(s.lasts for s in cut)):
        raise Unreadable("which of its pictures are from before a cut can't be told")
    return before


def picture(folder: Path, read: Read = Path.read_bytes) -> dict[str, int]:
    """{startMs, pictures} of a video rendition's folder.

    A picture lasts, as decoded, until the next one is decoded, which is not
    how long it is shown where they come at uneven times; where the edit list
    would hide a picture by one of the two and not by the other, neither
    number is told. Nor are they for a rendition that begins with pictures
    shown before its first key picture, as one cut out of a stream of open
    groups does: they were made from pictures that aren't there, so a decoder
    may show them or not. Pictures from before a cut (_from_before_a_cut) are
    there to be decoded, not to be seen: they don't count, and the start is
    that of the first one after them. Where any other picture gives way to the
    next in less than a millisecond, `pictures` is left out: counting it could
    hide that another is gone."""
    shown = _held(folder, read)
    if shown.track.rate is not None:
        raise Unreadable("a sound where the picture belongs")
    order = sorted(shown.samples, key=lambda s: s.at)
    if order[0].at != shown.samples[0].at:
        raise Unreadable("it begins with pictures of a group that isn't there")
    if any(s.at == after.at for s, after in pairwise(order)):
        raise Unreadable("two pictures at the same time")
    cut = order[_from_before_a_cut(shown, order):]
    passed = False
    for s, after in pairwise(cut):
        if (shown.track.media is not None and s.at < shown.track.media
                and (after.at <= shown.track.media) != shown.hides(s)):
            raise Unreadable("a picture the edit list may hide or not")
        passed = passed or not shown.hides(s) and (after.at - s.at) * 1000 < shown.track.scale
    start = {"startMs": shown.ms(_start_of(shown, cut).at)}
    if passed:
        log.warning("packager.measured.left_out", what=str(folder.name), number="pictures",
                    why="pictures are passed over in no time")
        return start
    return {**start, "pictures": sum(1 for s in cut if not shown.hides(s))}


def sound(folder: Path, mode: str | None = None, read: Read = Path.read_bytes) -> int:
    """startMs of an audio rendition's folder: when the first sample of the
    sound itself is heard, behind what the encoder put before it, where the
    edit list doesn't hide that.

    A stereo rendition is always ffmpeg's AAC-LC (mode None), and has to say
    so itself (_stereo_priming). A surround one is a copy, nothing before it,
    or an encode of ffmpeg's (`mode`); a mode that isn't known does where both
    come to the same."""
    shown = _held(folder, read)
    track = shown.track
    if track.rate is None:
        raise Unreadable("a picture where the sound belongs")
    if any(a.at + a.lasts > b.at for a, b in pairwise(shown.samples)):
        raise Unreadable("its packets overlap")
    first = _start_of(shown, shown.samples)
    begins = shown.samples[0].at
    if mode == COPY:
        before = [0]
    elif track.rate != track.scale:
        raise Unreadable("its clock doesn't count samples")
    elif mode == ENCODE:
        before = [SURROUND_PRIMING]
    elif mode is None:
        before = [_stereo_priming(shown)]
    else:
        before = [0, SURROUND_PRIMING]
    starts = {shown.ms(first.at if not n else begins + n) for n in before}
    if len(starts) != 1:
        raise Unreadable("it isn't known whether it is a copy or an encode")
    return starts.pop()


def _stereo_priming(shown: _Shown) -> int:
    """How many samples ffmpeg's AAC encoder put before a stereo sound: known
    where its first packet carries that encoder's name and lasts as long as
    one of AAC-LC does."""
    if not _AAC_IDENT.search(shown.first) or shown.samples[0].lasts != AAC_PRIMING:
        raise Unreadable("its first packet doesn't say which encoder made it")
    return AAC_PRIMING


# ---------------------------------------------------------------- subtitles

_TIMING = re.compile(r"[ \t]*(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}[ \t]+-->[ \t]+"
                     r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}(?:[ \t].*)?")
_IDX_ENTRY = re.compile(r"timestamp: *-?[0-9]{2,}:[0-9]{2}:[0-9]{2}:[0-9]{3}, *filepos: *"
                        r"[0-9a-fA-F]+")


def _lines(data: bytes) -> list[str]:
    """A text file's lines, ended as WebVTT ends them. One that isn't UTF-8
    can't be read."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise Unreadable("a text that isn't UTF-8") from e
    return re.split(r"\r\n|\r|\n", text)


def webvtt(data: bytes) -> tuple[int, int]:
    """(cues, those that show nothing) of a WebVTT file: its timing lines, and
    those with nothing left below them once tags and white space are away."""
    lines = _lines(data)
    if not re.fullmatch(r"WEBVTT(?:[ \t].*)?", lines[0]):
        raise Unreadable("no WebVTT")
    cues = empty = 0
    at, block = 1, 0            # block: where the block at hand began
    while at < len(lines):
        line = lines[at]
        if not line:
            at, block = at + 1, at + 1
            continue
        if "-->" not in line:
            at += 1
            continue
        # A cue's timing line is the first of its block or the second, below
        # the cue's name; a reader begins a cue at one wherever it stands.
        if not _TIMING.fullmatch(line) or at - block > 1:
            raise Unreadable("a WebVTT with a timing line that can't be read")
        at += 1
        text = []
        while at < len(lines) and lines[at]:
            if "-->" in lines[at]:
                raise Unreadable("a WebVTT with a cue in another")
            text.append(lines[at])
            at += 1
        cues += 1
        shown = html.unescape(re.sub(r"<[^>]*(?:>|$)", "", "\n".join(text)))
        empty += not _something(shown)
    return cues, empty


def _something(text: str) -> bool:
    """Whether a text has a letter or a sign: anything but white space, a
    no-break space too, and characters that show nothing (_SHOWS_NOTHING)."""
    return bool(_SHOWS_NOTHING.sub("", text).strip())


def script(data: bytes) -> tuple[int, int]:
    """(events, those that show nothing) of an ASS or SSA script: the Dialogue
    lines of its [Events], and those whose text has nothing left once override
    blocks, breaks, hard spaces and white space are away."""
    section, fields, events, empty = "", 0, 0, 0
    for line in _lines(data):
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line.lower()
            continue
        key, colon, rest = line.partition(":")
        key = key.strip().lower()
        if not colon or key not in ("format", "dialogue"):
            continue
        if section != "[events]":
            if key == "dialogue":
                raise Unreadable("a script with an event outside its events")
            continue
        if key == "format":
            names = [n.strip().lower() for n in rest.split(",")]
            if fields or names[-1] != "text":
                raise Unreadable("a script whose events have no format of their own")
            fields = len(names)
            continue
        values = rest.split(",", fields - 1) if fields else []
        if not fields or len(values) != fields:
            raise Unreadable("a script with an event that can't be read")
        events += 1
        shown = re.sub(r"\{[^}]*\}|\\[Nnh]", "", values[-1])
        empty += not _something(shown)
    if not fields:
        raise Unreadable("no script with events")
    return events, empty


def pgs(data: bytes) -> int:
    """How many display sets a PGS file has, those that clear the screen too:
    each begins with its composition and ends with its end segment."""
    at, sets, inside = 0, 0, False
    while at < len(data):
        if at + 13 > len(data) or data[at:at + 2] != b"PG":
            raise Unreadable("a PGS file that is cut short")
        kind, size = struct.unpack_from(">BH", data, at + 10)
        at += 13 + size
        if kind not in (0x14, 0x15, 0x16, 0x17, 0x80) or at > len(data):
            raise Unreadable("a PGS file that is cut short")
        if (kind == 0x16) == inside:
            raise Unreadable("a PGS file with a display set without a beginning or an end")
        inside = kind != 0x80
        sets += kind == 0x80
    if inside:
        raise Unreadable("a PGS file that is cut short")
    return sets


def vobsub(data: bytes) -> int:
    """How many pictures the index of a VobSub lists."""
    lines = _lines(data)
    if not lines[0].startswith("# VobSub index file"):
        raise Unreadable("no VobSub index")
    entries = [x for x in lines if x.lstrip().lower().startswith("timestamp")]
    if any(not _IDX_ENTRY.fullmatch(x.strip()) for x in entries):
        raise Unreadable("a VobSub index with an entry that can't be read")
    if sum(x.startswith("id:") for x in lines) > 1:
        raise Unreadable("a VobSub index of several languages")
    return len(entries)


def _text(count: Callable[[bytes], tuple[int, int]], data: bytes) -> dict[str, int]:
    cues, empty = count(data)
    return {"cues": cues, "emptyCues": empty}


def lines_of(form: Any, data: bytes) -> dict[str, int]:
    """{cues, emptyCues} of a subtitle's file of that format, cues alone of
    pictures. A file without a byte is a stream without a cue: its rendition
    has none, whatever its format."""
    if form in ("webvtt", *rec.STYLED_FORMATS) and data:
        return _text(webvtt if form == "webvtt" else script, data)
    if form == "webvtt":
        return {"cues": 0, "emptyCues": 0}
    if form in ("pgs", "vobsub"):
        return {"cues": (pgs if form == "pgs" else vobsub)(data)} if data else {"cues": 0}
    raise Unreadable(f"a subtitle of the format {str(form)[:20]!r}")


# ---------------------------------------------------------------- a package

def _said(what: str, count: Callable[[], dict[str, int]]) -> dict[str, int]:
    """What `count` measured, or nothing, logged with why. A file that isn't
    there is why; a read the storage fails is the run's failure, as anywhere
    else."""
    try:
        return count()
    except (FileNotFoundError, ValueError, IndexError, struct.error) as e:
        log.warning("packager.measured.left_out", what=what, why=str(e)[:200])
        return {}


def numbers(
    package: dict[str, Any], folder: Path, *,
    mode: Callable[[dict[str, Any]], str] = lambda entry: str(entry.get("mode")),
    read: Read = Path.read_bytes,
) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Of each entry of a manifest or a package record: the entry, and the
    numbers measured in the files it names under `folder`, those that can't
    be told left out. `mode` says how a surround rendition was made, `read`
    reads a file whole."""
    renditions = package.get("renditions") or {}
    for v in renditions.get("video") or []:
        yield v, _said(v["dir"], lambda v=v: picture(folder / v["dir"], read))
    for a in renditions.get("audio") or []:
        yield a, _said(a["dir"], lambda a=a: {"startMs": sound(folder / a["dir"], read=read)})
    for a in renditions.get("audioSurround") or []:
        yield a, _said(a["dir"], lambda a=a: {"startMs": sound(folder / a["dir"], mode(a), read)})
    for s in package.get("subtitles") or []:
        for entry in (s, s.get("styled")):
            if entry:
                yield entry, _said(entry["path"], lambda e=entry: lines_of(
                    e.get("format") or "webvtt", read(folder / e["path"])))


def _length(folder: Path) -> dict[str, int]:
    """{durationMs} of a rendition's folder: how long after its first segment
    begins its last one ends, by the durations its playlist gives them, which
    a reader of the package holds the number to."""
    _listed(folder / "playlist.m3u8", Path.read_bytes)
    lasts = re.findall(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?),", (folder / "playlist.m3u8").read_text(),
                       re.MULTILINE)
    return {"durationMs": _whole(sum(map(Fraction, lasts), Fraction(0)) * 1000)}


def measure(manifest: dict[str, Any], folder: Path) -> None:
    """Write the numbers of a package that was just built into its manifest,
    and how long each rendition is (durationMs)."""
    for entry, found in numbers(manifest, folder):
        entry.update(found)
    for kind in ("video", "audio", "audioSurround"):
        for entry in manifest["renditions"].get(kind) or []:
            entry.update(_said(entry["dir"], lambda d=entry["dir"]: _length(folder / d)))
