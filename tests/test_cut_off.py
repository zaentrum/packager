"""A file that ends before its container says it does is refused, however long
its streams seem: a held picture, stored early, or a loss shorter than any
rendition may lack, leaves every length looking right."""

from __future__ import annotations

import io
import os
import struct
from pathlib import Path

import pytest
from test_half_a_film import REAL
from test_healthy_lengths import _ff, _film, _handoff
from test_package_real import _package

from packager import cutoff
from packager import packager as pk
from packager.machine import NotReady


def _box(kind: str, content: bytes, *, long: bool = False) -> bytes:
    if long:
        return struct.pack(">I4sQ", 1, kind.encode(), 16 + len(content)) + content
    return struct.pack(">I4s", 8 + len(content), kind.encode()) + content


def _element(ident: str, content: bytes, *, width: int = 8, size: int | None = None) -> bytes:
    """An EBML element, its size in `width` bytes; `size` None is the content's."""
    size = len(content) if size is None else size
    return (bytes.fromhex(ident) + ((1 << 7 * width) | size).to_bytes(width, "big") + content)


def _mkv(*, width: int = 8, unknown: bool = False, void: bool = False) -> bytes:
    head = _element("1A45DFA3", b"\x42\x86\x81\x01", width=1)
    cluster = _element("1F43B675", b"x" * 100, width=1)
    size = (1 << 7 * width) - 1 if unknown else None
    return (head + (_element("EC", b"\0" * 9, width=1) if void else b"")
            + _element("18538067", cluster, width=width, size=size))


def _missing(tmp_path: Path, data: bytes) -> int:
    path = tmp_path / "f"
    path.write_bytes(data)
    return cutoff.missing_bytes(path)


MP4 = _box("ftyp", b"isom") + _box("moov", b"m" * 40) + _box("mdat", b"d" * 100)


@pytest.mark.parametrize(("data", "missing"), [
    (MP4, 0),
    (MP4[:-1], 1),
    (MP4[:-60], 60),
    # The size in 64 bits.
    (_box("ftyp", b"isom") + _box("mdat", b"d" * 100, long=True)[:-7], 7),
    # A fragment that is not all there.
    (MP4 + _box("moof", b"f" * 50)[:-5], 5),
    # A box that holds no media may end early: nothing of the film is gone.
    (MP4 + _box("free", b"\0" * 50)[:-5], 0),
    # A box that lasts to the end of the file says nothing.
    (_box("ftyp", b"isom") + struct.pack(">I4s", 0, b"mdat") + b"d" * 9, 0),
    (MP4 + b"\0\0\0", 0),
], ids=["whole", "a-byte", "cut", "64-bit", "fragment", "free", "to-the-end", "trailing"])
def test_an_mp4_that_ends_inside_its_media(data: bytes, missing: int, tmp_path: Path) -> None:
    assert _missing(tmp_path, data) == missing


@pytest.mark.parametrize(("data", "missing"), [
    (_mkv(), 0),
    (_mkv()[:-30], 30),
    (_mkv(width=4)[:-1], 1),
    (_mkv(void=True)[:-30], 30),
    # A writer that could not go back left the size open: nothing is said.
    (_mkv(unknown=True)[:-30], 0),
    (_mkv(width=1, unknown=True)[:-30], 0),
    # More after the Segment than it says is no lack.
    (_mkv() + b"\0" * 20, 0),
], ids=["whole", "cut", "short-size", "after-padding", "unknown", "unknown-short", "longer"])
def test_a_matroska_file_that_ends_inside_its_segment(
    data: bytes, missing: int, tmp_path: Path,
) -> None:
    assert _missing(tmp_path, data) == missing


@pytest.mark.parametrize("data", [b"", b"x", b"RIFF\x10\0\0\0AVI " + b"\0" * 4, _mkv()[:12],
                                  b"\x47" + b"\0" * 400],
                         ids=["empty", "a-byte", "avi", "half-a-head", "mpeg"])
def test_a_file_that_says_nothing_of_it(data: bytes, tmp_path: Path) -> None:
    assert _missing(tmp_path, data) == 0


def _chunk(kind: bytes, content: bytes, *, size: int | None = None) -> bytes:
    """A RIFF chunk, of an even length in the file whatever it says."""
    said = len(content) if size is None else size
    return kind + struct.pack("<I", said) + content + b"\0" * (len(content) % 2)


def _list(form: bytes, content: bytes, *, kind: bytes = b"LIST", size: int | None = None) -> bytes:
    return _chunk(kind, form + content, size=size)


def _riff(form: bytes, *chunks: bytes, size: int | None = None) -> bytes:
    return _list(form, b"".join(chunks), kind=b"RIFF", size=size)


def _avi(movi: int | None = None, riff: int | None = None) -> bytes:
    """An AVI: heads, padding of an odd length, the movie list and the index."""
    return _riff(b"AVI ", _list(b"hdrl", b"h" * 20), _chunk(b"JUNK", b"j" * 7),
                 _list(b"movi", b"m" * 100, size=movi), _chunk(b"idx1", b"i" * 16), size=riff)


# OpenDML: what is past the first gigabyte comes in lists of its own.
OPENDML = _avi() + _riff(b"AVIX", _list(b"movi", b"n" * 100))


@pytest.mark.parametrize(("data", "missing"), [
    (_avi(), 0),
    (_avi()[:-40], 16),             # inside the movie list
    (_avi()[:-10], 0),              # inside the index alone: the film is all there
    (OPENDML, 0),
    (OPENDML[:-30], 30),
    (OPENDML[:len(_avi()) + 6], 0),  # where one list ends: nothing says more
    # A RIFF's own size is wrong in files that lack nothing.
    (_avi(riff=10_000), 0),
    (_avi(riff=8), 0),
    # A writer that could not go back to the sizes.
    (_avi(movi=0xFFFFFFFF, riff=0xFFFFFFFF), 0),
    (_avi(movi=0)[:-40], 0),
    (_avi() + bytes(4000), 0),
], ids=["whole", "cut", "index-cut", "opendml", "opendml-cut", "opendml-boundary",
        "riff-too-long", "riff-too-short", "unwritten", "unwritten-zero", "zeros-after"])
def test_an_avi_that_ends_inside_its_movie_list(data: bytes, missing: int, tmp_path: Path) -> None:
    assert _missing(tmp_path, data) == missing


@pytest.mark.parametrize(("data", "whole"), [
    (_mkv(), True),
    (_mkv(void=True) + b"\0" * 20, True),
    (_mkv()[:-30], False),
    (_mkv(unknown=True), False),
    (_mkv()[:12], False),
    (MP4, False),
], ids=["whole", "more-after", "cut", "unknown", "half-a-head", "mp4"])
def test_a_matroska_file_that_says_its_length_and_is_that_long(
    data: bytes, whole: bool, tmp_path: Path,
) -> None:
    path = tmp_path / "f"
    path.write_bytes(data)
    assert cutoff.whole_segment(path) is whole


def test_no_more_than_the_heads_is_read_of_a_file_of_many_fragments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A buffer is as large as the storage suggests, a megabyte on a share: it
    would be filled anew at nearly every head."""
    path = tmp_path / "f.mp4"
    path.write_bytes(_box("ftyp", b"isom") + 200 * (
        _box("moof", b"f" * 40) + _box("mdat", b"d" * 5000)))
    read: list[int] = []

    class Counted(io.FileIO):
        def read(self, count: int = -1) -> bytes:
            got = super().read(count)
            read.append(len(got))
            return got

        def readinto(self, buffer) -> int:
            got = super().readinto(buffer)
            read.append(got)
            return got

    def opened(self: Path, mode: str = "r", buffering: int = -1, **_more):
        raw = Counted(self, mode)
        return raw if buffering == 0 else io.BufferedReader(raw, 1 << 20)

    monkeypatch.setattr(Path, "open", opened)
    assert cutoff.missing_bytes(path) == 0
    assert 0 < sum(read) <= 402 * 16      # one head for each box


def test_the_run_is_refused_for_a_cut_file_and_says_which(tmp_path: Path) -> None:
    original, made = tmp_path / "film.mp4", tmp_path / "prepared.mp4"
    original.write_bytes(MP4)
    made.write_bytes(MP4)
    pk._check_whole(original, [made, original, made], "re-encode it")
    pk._check_whole(tmp_path / "gone.mp4", [made], "re-encode it")   # nothing to hold it to
    made.write_bytes(MP4[:-9])
    with pytest.raises(pk.PackageError, match=r"^the source is cut off: a file made of the "
                                              r"original \(prepared\.mp4\) ends 9 bytes before "
                                              r"its container says it does: re-encode it$"):
        pk._check_whole(original, [made], "re-encode it")
    original.write_bytes(MP4[:-3])
    for remedy, mend in (("re-encode it", "package it again"),
                         (pk.PACKAGE_EXTRA, pk.PACKAGE_EXTRA)):
        with pytest.raises(pk.PackageError) as refused:
            pk._check_whole(original, [original], remedy)
        assert str(refused.value) == (
            "the source is cut off: the original ends 3 bytes before its container says it "
            f"does: check or replace the original, then {mend}")


@pytest.mark.parametrize("fails", ["gone", "denied"])
def test_a_storage_that_fails_the_look_at_a_file_s_end_is_waited_for(
    fails: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def looks(_path: Path) -> int:
        raise OSError(5, "Input/output error") if fails == "gone" else PermissionError(13, "no")

    monkeypatch.setattr(cutoff, "missing_bytes", looks)
    monkeypatch.setattr(cutoff, "whole_segment", looks)
    with pytest.raises(NotReady if fails == "gone" else PermissionError):
        pk._check_whole(tmp_path / "f", [], "re-encode it")
    with pytest.raises(NotReady if fails == "gone" else PermissionError):
        pk._says_all_is_there(tmp_path / "f")


# ------------------------------------------------------------ real files


def _a_little_cut(tmp_path: Path, ext: str) -> Path:
    """A film without its last 0.5 % of bytes: less than any rendition may lack."""
    src = _film(tmp_path / f"f.{ext}")
    if ext == "mp4":            # its head at the front, so the cut leaves it readable
        front = tmp_path / "front.mp4"
        _ff("-i", src, "-c", "copy", "-movflags", "+faststart", front)
        src = front
    # An AVI's index comes last, and losing that loses nothing of the film.
    media = src.read_bytes().rindex(b"idx1") if ext == "avi" else src.stat().st_size
    os.truncate(src, int(media * 0.995))
    return src


@REAL
@pytest.mark.parametrize("how", ["as-it-is", "handoff"])
@pytest.mark.parametrize("ext", ["mkv", "mp4", "avi"])
def test_a_film_that_lost_less_than_a_rendition_may_is_refused(
    ext: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _a_little_cut(tmp_path, ext)
    inbox = _handoff(tmp_path, src) if how == "handoff" else None
    with pytest.raises(pk.PackageError, match=r"the source is cut off: the original ends \d+ "
                                              r"bytes before"):
        _package(tmp_path, monkeypatch, src, inbox)


@REAL
@pytest.mark.parametrize("made", ["prepared.mkv", "v1.mkv"])
def test_a_file_the_transcoder_made_that_is_cut_off_is_refused_and_named(
    made: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every file the package is made of is asked, not the original alone."""
    src = _film(tmp_path / "f.mkv")
    inbox = _handoff(tmp_path, src)
    os.truncate(inbox / made, int((inbox / made).stat().st_size * 0.995))
    with pytest.raises(pk.PackageError, match=rf"the source is cut off: a file made of the "
                                              rf"original \({made}\) ends \d+ bytes before its "
                                              r"container says it does: re-encode it$"):
        _package(tmp_path, monkeypatch, src, inbox)


@REAL
def test_a_whole_avi_with_a_wrong_riff_size_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _film(tmp_path / "f.avi")
    data = bytearray(src.read_bytes())
    struct.pack_into("<I", data, 4, len(data) + 5000)
    src.write_bytes(data)
    _package(tmp_path, monkeypatch, src, None)
