"""A video rendition's playlist adds up to what its segments show: shaka gives
each segment its samples' durations, which are decode times, and where those
fall behind the times to show at (uneven pictures, decoded out of their order)
the durations are written again. The segments are never written."""

from __future__ import annotations

import errno
import os
import struct
from pathlib import Path

import pytest

from packager import fragments, hls
from packager import packager as pk
from packager.machine import NotReady

SCALE = 1000


def _box(kind: str, *content: bytes) -> bytes:
    data = b"".join(content)
    return struct.pack(">I4s", 8 + len(data), kind.encode()) + data


def _full(kind: str, version: int, flags: int, *content: bytes) -> bytes:
    return _box(kind, bytes([version]), flags.to_bytes(3, "big"), *content)


def _u(*values: int) -> bytes:
    return b"".join(struct.pack(">I", v) for v in values)


def _init(*, long_header: bool = False, sample: int = 0, edits: tuple[int, ...] = (),
          version: int = 0) -> bytes:
    """`edits`: the media times of an edit list's entries, -1 an empty edit."""
    times = struct.pack(">QQ", 0, 0) if long_header else _u(0, 0)
    mdhd = _full("mdhd", int(long_header), 0, times, _u(SCALE), _u(0))
    trex = _full("trex", 0, 0, _u(1, 1, sample, 0, 0))
    rows = b"".join(struct.pack(">QqI" if version else ">IiI", 0, at, 0x10000) for at in edits)
    edts = [_box("edts", _full("elst", version, 0, _u(len(edits)), rows))] if edits else []
    return (_box("ftyp", b"iso6")
            + _box("moov", _box("trak", *edts, _box("mdia", mdhd)), _box("mvex", trex)))


def _segment(start: int, samples: list[tuple[int, int]], *, version: int = 0,
             each: int | None = None) -> bytes:
    """One fragment decoded from `start`: (duration, composition offset) per
    sample; `each` in the fragment's header stands in for the durations."""
    tfhd = (_full("tfhd", 0, 0x020000, _u(1)) if each is None
            else _full("tfhd", 0, 0x020000 | 0x08, _u(1, each)))
    tfdt = _full("tfdt", version, 0, struct.pack(">Q" if version else ">I", start))
    flags = 0x001 | 0x200 | 0x800 | (0x100 if each is None else 0)
    rows = b"".join((b"" if each is not None else _u(d)) + _u(1)
                    + struct.pack(">i" if version else ">I", off) for d, off in samples)
    trun = _full("trun", version, flags, _u(len(samples), 0), rows)
    return (_box("styp", b"msdh") + _box("moof", _box("traf", tfhd, tfdt, trun))
            + _box("mdat", b"\x00" * 32))


def _rendition(d: Path, said: list[float], segments: list[bytes], *, target: int = 7,
               init: bytes | None = None) -> Path:
    (d / "init.mp4").write_bytes(init or _init())
    lines = ["#EXTM3U", f"#EXT-X-TARGETDURATION:{target}", '#EXT-X-MAP:URI="init.mp4"']
    for n, (seconds, data) in enumerate(zip(said, segments, strict=True), 1):
        (d / f"seg-{n}.m4s").write_bytes(data)
        lines += [f"#EXTINF:{seconds:.3f},", f"seg-{n}.m4s"]
    (d / "playlist.m3u8").write_text("\n".join([*lines, "#EXT-X-ENDLIST"]) + "\n")
    return d / "playlist.m3u8"


def _durations(playlist: Path) -> list[float]:
    return [float(x.split(":")[1].rstrip(",")) for x in playlist.read_text().splitlines()
            if x.startswith("#EXTINF")]


def _held(version: int = 0) -> list[bytes]:
    """Six seconds, four, and one picture shown ten seconds after the last
    but decoded right behind it."""
    return [_segment(0, [(3000, 0), (3000, 0)], version=version),
            _segment(6000, [(2000, 0), (2000, 0)], version=version),
            _segment(10000, [(40, 10000)], version=version)]


def test_pictures_shown_before_they_are_decoded_count_where_shown(tmp_path: Path) -> None:
    """A composition offset below 0, which only a run of version 1 says."""
    segments = [_segment(0, [(2000, 2000), (2000, -2000), (2000, 0)], version=1)]
    playlist = _rendition(tmp_path, [1.0], segments)
    assert fragments.retime(playlist) and _durations(playlist) == [6.0]


@pytest.mark.parametrize("version", [0, 1])
def test_the_durations_are_when_the_segments_are_shown(version: int, tmp_path: Path) -> None:
    playlist = _rendition(tmp_path, [6.0, 4.0, 0.04], _held(version))
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.m*[!8]")}
    assert fragments.retime(playlist)
    # The second segment lasts to where the last picture is shown.
    assert _durations(playlist) == [6.0, 14.0, 0.04]
    assert hls.playlist_stats(playlist).duration == pytest.approx(20.04)
    assert "#EXT-X-TARGETDURATION:14" in playlist.read_text().splitlines()
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.m*[!8]")} == before and before


@pytest.mark.parametrize(("version", "edits"), [(0, (1500,)), (1, (1500,)), (0, (-1, 1500))],
                         ids=["short", "long", "after-an-empty-edit"])
def test_what_an_edit_list_hides_is_not_counted(
    version: int, edits: tuple[int, ...], tmp_path: Path,
) -> None:
    """A copy of a cut MP4 holds what comes before the cut: shaka counts its
    first segment without it, and so does this."""
    init = _init(edits=edits, version=version)
    segments = [_segment(0, [(8000, 0)]), _segment(8000, [(6000, 0)])]
    playlist = _rendition(tmp_path, [6.5, 6.0], segments, init=init)
    written = playlist.read_text()
    assert not fragments.retime(playlist) and playlist.read_text() == written
    playlist = _rendition(tmp_path, [8.0, 6.0], segments, init=init)
    assert fragments.retime(playlist) and _durations(playlist) == [6.5, 6.0]


def test_a_segment_that_shows_nothing_leaves_the_playlist(tmp_path: Path) -> None:
    segments = [_segment(0, [(6000, 0)]), _segment(6000, [(6000, 0)])]
    playlist = _rendition(tmp_path, [1.0, 1.0], segments, init=_init(edits=(7000,)))
    assert not fragments.retime(playlist)


@pytest.mark.parametrize(("samples", "lasts"), [
    # Pictures out of their order: the one shown last, at 7000, is decoded
    # early and lasts, as decoded, to where the next is: it shows for one
    # picture, the shortest here.
    ([(3000, 0), (1040, 4000), (40, 0)], 7.04),
    # A picture decoded last and said to last long is shown that long.
    ([(3000, 0), (10000, 0)], 13.0),
], ids=["decoded-early", "held"])
def test_how_long_the_last_picture_shows(
    samples: list[tuple[int, int]], lasts: float, tmp_path: Path,
) -> None:
    playlist = _rendition(tmp_path, [1.0], [_segment(0, samples)], target=20)
    assert fragments.retime(playlist) and _durations(playlist) == [lasts]


def test_one_picture_s_length_is_the_rendition_s(tmp_path: Path) -> None:
    """The last segment may hold no picture that lasts just one."""
    segments = [_segment(0, [(40, 0), (960, 0)]), _segment(1000, [(3000, 0), (1040, 4000)])]
    playlist = _rendition(tmp_path, [1.0, 1.0], segments)
    assert fragments.retime(playlist) and _durations(playlist) == [1.0, 7.04]


def test_a_tick_is_no_pictures_length(tmp_path: Path) -> None:
    """A cut MP4's copy gives each picture from before the cut a tick: the
    last picture of the rendition lasts as long as the shortest of the others,
    not a tick. Without ticks named, as ever."""
    segments = [_segment(0, [(1, 0), (2999, 0), (3000, 0)]),
                _segment(6000, [(2000, 0), (2000, 0)]),
                _segment(10000, [(40, 10000)])]
    for ticks, last in ((0.001, 0.04), (0.0, 0.001)):
        playlist = _rendition(tmp_path, [6.0, 4.0, 0.04], segments)
        assert fragments.retime(playlist, ticks=ticks)
        assert _durations(playlist) == [6.0, 14.0, last]


def test_a_storage_that_fails_the_segments_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(_playlist: Path, **_kw: float) -> bool:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(fragments, "retime", fails)
    with pytest.raises(NotReady, match="own rendition can't be read: Input/output error"):
        pk._retime(tmp_path / "playlist.m3u8")


def test_the_target_duration_is_never_lowered(tmp_path: Path) -> None:
    playlist = _rendition(tmp_path, [6.0, 4.0, 0.04], _held(), target=30)
    assert fragments.retime(playlist)
    assert "#EXT-X-TARGETDURATION:30" in playlist.read_text().splitlines()


@pytest.mark.parametrize("off", [0.0, 0.4], ids=["exact", "a-little"])
def test_durations_that_say_when_the_segments_are_shown_stay(off: float, tmp_path: Path) -> None:
    segments = [_segment(0, [(6000, 80)]), _segment(6000, [(6000, 80)])]
    playlist = _rendition(tmp_path, [6.0 + off, 6.0], segments)
    written = playlist.read_text()
    assert not fragments.retime(playlist) and playlist.read_text() == written


@pytest.mark.parametrize("said", [[9.0, 3.0, 6.0], [6.0, 6.0, 5.0]],
                         ids=["a-place-inside", "the-sum"])
def test_off_in_a_place_or_in_all(said: list[float], tmp_path: Path) -> None:
    """A sum that is right says nothing of where a segment is."""
    segments = [_segment(n * 6000, [(6000, 0)]) for n in range(3)]
    playlist = _rendition(tmp_path, said, segments)
    assert fragments.retime(playlist) and _durations(playlist) == [6.0, 6.0, 6.0]


def test_a_picture_is_shown_as_long_as_its_header_or_init_says(tmp_path: Path) -> None:
    segments = [_segment(0, [(0, 0)] * 2, each=3000), _segment(6000, [(0, 0)], each=6000)]
    playlist = _rendition(tmp_path, [1.0, 1.0], segments)
    assert fragments.retime(playlist) and _durations(playlist) == [6.0, 6.0]
    # From the init section's default, with a header of a long timescale.
    plain = (_box("moof", _box("traf", _full("tfhd", 0, 0x020000, _u(1)),
                               _full("tfdt", 0, 0, _u(0)),
                               _full("trun", 0, 0, _u(2)))) + _box("mdat", b""))
    playlist = _rendition(tmp_path, [1.0], [plain], init=_init(long_header=True, sample=2500))
    assert fragments.retime(playlist) and _durations(playlist) == [5.0]


@pytest.mark.parametrize("before", [(), (0x02,), (0x01, 0x02)],
                         ids=["alone", "description-index", "offset-and-index"])
def test_a_default_duration_follows_what_the_fragment_header_holds_before_it(
    before: tuple[int, ...], tmp_path: Path,
) -> None:
    """A base data offset (8 bytes) and a sample description index (4) stand
    before the default duration, each only where the header's flags say so."""
    fields = (struct.pack(">Q", 0) if 0x01 in before else b"") + (_u(1) if 0x02 in before else b"")
    tfhd = _full("tfhd", 0, 0x020000 | 0x08 | sum(before), _u(1), fields, _u(3000))
    segment = (_box("moof", _box("traf", tfhd, _full("tfdt", 0, 0, _u(0)),
                                 _full("trun", 0, 0, _u(2)))) + _box("mdat", b""))
    playlist = _rendition(tmp_path, [1.0], [segment])
    assert fragments.retime(playlist) and _durations(playlist) == [6.0]


def _long(data: bytes) -> bytes:
    """A box with its size in 64 bits, as one of 4 GiB or more has to say it."""
    size, kind = struct.unpack_from(">I4s", data)
    return struct.pack(">I4sQ", 1, kind, size + 8) + data[8:]


@pytest.mark.parametrize("where", ["init", "fragment", "media"])
def test_a_box_that_says_its_size_in_64_bits_is_read(where: str, tmp_path: Path) -> None:
    mdhd = _full("mdhd", 0, 0, _u(0, 0), _u(SCALE), _u(0))
    init = (_box("ftyp", b"iso6") + _long(_box("moov", _long(_box("trak", _box("mdia", mdhd))))))
    moof = _box("moof", _box("traf", _full("tfhd", 0, 0x020000, _u(1)),
                             _full("tfdt", 0, 0, _u(0)),
                             _full("trun", 0, 0x100, _u(1), _u(6000))))
    # Media data ahead of the fragment has to be stepped over by its own size.
    media = _box("mdat", b"\x00" * 32)
    segment = (_long(media) + moof if where == "media" else
               (_long(moof) if where == "fragment" else moof) + media)
    playlist = _rendition(tmp_path, [1.0], [segment], init=init if where == "init" else None)
    assert fragments.retime(playlist) and _durations(playlist) == [6.0]


@pytest.mark.parametrize("segments", [
    [_segment(6000, [(6000, 0)]), _segment(0, [(6000, 0)])],     # the clock goes back
    [_segment(0, [(6000, 0)]), _box("mdat", b"x")],              # one says nothing
], ids=["falling", "no-samples"])
def test_times_that_tell_nothing_change_nothing(segments: list[bytes], tmp_path: Path) -> None:
    playlist = _rendition(tmp_path, [1.0, 1.0], segments)
    written = playlist.read_text()
    assert not fragments.retime(playlist) and playlist.read_text() == written
