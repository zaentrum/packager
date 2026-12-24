"""Each stream is held against the end its file states for it. A file cut at its
end keeps a held picture, which is stored early, and looks whole while its sound
is gone. A track that is shorter on purpose says so, or says nothing and ends
where its packets do in a file that is whole."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
from functools import partial
from pathlib import Path

import pytest
from test_cut_off import _mkv
from test_half_a_film import REAL, _check, _probed, _stream
from test_healthy_lengths import BURSTS, HELD, _ff, _film, _handoff
from test_package_real import _package
from test_short_rendition import _probe, _Run

from packager import hls
from packager import packager as pk


@pytest.mark.parametrize(("container", "stream", "whole", "end"), [
    ("matroska,webm", _stream(0, DURATION="00:00:40.000"), 100.0, 40.0),
    # The file's own tag, not one copied from the file it was cut from.
    ("matroska,webm", _stream(0, **{"DURATION": "00:00:40.000", "DURATION-eng": "00:01:30.000"}),
     100.0, 40.0),
    ("matroska,webm", _stream(0, **{"DURATION-eng": "00:00:40.000"}), 100.0, 40.0),
    # Nothing ends after its file.
    ("matroska,webm", _stream(0, **{"DURATION-eng": "00:05:00.000"}), 100.0, 100.0),
    ("matroska,webm", _stream(0), 100.0, None),
    # A stream's own start and duration: a track that starts late.
    ("mov,mp4,m4a,3gp,3g2,mj2", _stream(0, 13, start="7.000000"), 20.0, 20.0),
    ("avi", _stream(0, 30), 0.0, 30.0),
    # Lengths that are guessed from the packets, or are the file's.
    ("mpegts", _stream(0, 40), 100.0, None),
    ("mpeg", _stream(0, 40), 100.0, None),
    ("asf", _stream(0, 40), 100.0, None),
], ids=["tag", "fresh-tag", "language-tag", "stale-tag", "none", "late", "avi", "ts", "mpg", "asf"])
def test_where_a_stream_is_said_to_end(
    container: str, stream: dict, whole: float, end: float | None,
) -> None:
    probe = pk._Probe(container=container, duration_ms=int(whole * 1000), video=stream,
                      audio=[], subtitles=[], video_index=0, start_time=0.0)
    assert pk._stated_end(probe, stream) == end


def _held_lines(*ends: tuple[int, float], damaged: str = "") -> list[str]:
    """A listing: for each stream one packet at 0 and one that ends at `end`."""
    lines = [f"stream_index={i}|pts_time={at}|duration_time=1.0|flags=K_\n"
             for i, end in ends for at in (0.0, end - 1.0)]
    return lines + ([f"damaged={damaged}\n"] if damaged else [])


def _lists(mp: pytest.MonkeyPatch, lines: list[str]) -> None:
    def packets(_path: Path, zero: float, of):
        return of(lines, zero)

    mp.setattr(pk, "_source_packets", packets)
    mp.setattr(pk, "_packaged_reach", lambda _playlist, seconds: seconds)


@pytest.mark.parametrize(("sound", "damaged", "why"), [
    (_stream(1, 100), "", r"the original's sound stream 1 \(English\) states 100\.0 s and ends "
                          r"at 60\.0 s"),
    (_stream(1, DURATION="00:01:40.000"), "", r"states 100\.0 s and ends at 60\.0 s"),
    (_stream(1), "partial file", r"the original's sound stream 1 \(English\) ends at 60\.0 s of "
                                 r"100\.0 s and the file is damaged \(partial file\)"),
    # It says it is shorter, or says nothing in a file that is whole.
    (_stream(1, 60), "", None),
    (_stream(1, 60), "partial file", None),
    (_stream(1), "", None),
], ids=["states-more", "tag-states-more", "damaged", "states-so", "states-so-damaged", "whole"])
def test_each_stream_is_held_by_itself(
    sound: dict, damaged: str, why: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sound's rendition holds all the file does of it, and the file looks
    whole by its held picture."""
    sound = {**sound, "tags": {**sound["tags"], "language": "eng"}}
    _lists(monkeypatch, _held_lines((0, 100.0), (1, 60.0), damaged=damaged))
    probe = _probed(_stream(0, 100), sound)
    if why is None:
        return _check(tmp_path, probe, v0=100.0, a0=60.0)
    with pytest.raises(pk.PackageError, match=rf"a0 holds 60\.0 s of 100\.0 s \(.*{why}.*\): "
                                              r"check or replace the original, then package "
                                              r"it again$"):
        _check(tmp_path, probe, v0=100.0, a0=60.0)


def test_a_picture_that_lost_its_end_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lists(monkeypatch, _held_lines((0, 60.0), (1, 100.0)))
    with pytest.raises(pk.PackageError, match=r"v0 holds 60\.0 s of 100\.0 s \(the original's "
                                              r"picture stream 0 states 100\.0 s"):
        _check(tmp_path, _probed(_stream(0, 100), _stream(1, 100)), v0=60.0, a0=100.0)


def test_a_file_the_transcoder_made_is_named_as_such(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lists(monkeypatch, _held_lines((0, 100.0), (1, 60.0)))
    with pytest.raises(pk.PackageError, match=r"\(its file's sound stream 1 \(untagged\) states "
                                              r"100\.0 s and ends at 60\.0 s\): re-encode it$"):
        _check(tmp_path, _probed(_stream(0, 100), _stream(1, 100)), original="other.mp4",
               v0=100.0, a0=60.0)


def test_a_stream_may_end_a_little_before_it_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lists(monkeypatch, _held_lines((0, 100.0), (1, 99.0)))
    _check(tmp_path, _probed(_stream(0, 100), _stream(1, 100)), v0=100.0, a0=98.9)


def test_a_stream_ends_with_its_latest_packet_not_the_last_listed() -> None:
    """Pictures are stored out of the order they are shown in."""
    lines = [f"stream_index=0|pts_time={at}|duration_time=1.0|flags=K_\n"
             for at in (0.0, 3.0, 1.0, 2.0)]
    assert pk._listed(lines, 0.0, recording=False).ends == {0: 4.0}


@pytest.mark.parametrize(("data", "damaged", "held"), [
    # All there and read without complaint: the tag is not the last word.
    (_mkv(), "", False),
    # Its end is zeros, which no size tells.
    (_mkv(), "invalid as first byte of an ebml number", True),
    (_mkv()[:-30], "", True),
    # Written where the writer could not go back: nothing says how long it is.
    (_mkv(unknown=True), "", True),
    # Not Matroska: its lengths are its own heads'.
    (b"\0\0\0\x10ftypisom\0\0\0\0", "", True),
], ids=["whole", "damaged", "cut", "unknown-size", "mp4"])
def test_a_matroska_file_that_is_all_there_is_believed_over_its_tags(
    data: bytes, damaged: str, held: bool, tmp_path: Path,
) -> None:
    sound = _stream(1, DURATION="00:01:40.000")
    listed = pk._listed(_held_lines((0, 100.0), (1, 60.0), damaged=damaged), 0.0, recording=False)
    path = tmp_path / "film"
    path.write_bytes(data)
    why = pk._stops_short(_probed(_stream(0, 100), sound), sound, "sound", listed,
                          "the original", path)
    assert (why is not None) is held


@pytest.mark.parametrize(("said", "damaged"), [
    (["[matroska,webm @ 0x1] File ended prematurely"], "file ended prematurely"),
    (["[mov,mp4 @ 0x1] stream 1, offset 0x2: partial file"], "partial file"),
    (["[matroska,webm @ 0x1] 0x00 at pos 12 (0xc) invalid as first byte of an EBML number"],
     "invalid as first byte of an ebml number"),
    (["[h264 @ 0x1] Invalid NAL unit size (7942 > 7684)."], ""),
    # What a file says of itself is not what the reader says of the file.
    (["    title           : partial file"], ""),
], ids=["mkv", "mp4", "garbage", "decoder", "title"])
def test_what_the_reader_says_of_a_damaged_file(
    said: list[str], damaged: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(args, **kwargs):
        kwargs["stdout"].write("stream_index=0|pts_time=0.0|duration_time=1.0|flags=K_\n")
        return subprocess.CompletedProcess(args, 0, None, "\n".join(said) + "\n")

    monkeypatch.setattr(subprocess, "run", run)
    listed = pk._source_packets(tmp_path / "f.mkv", 0.0, partial(pk._listed, recording=False))
    assert listed.damaged == damaged and listed.ends == {0: 1.0}


# ------------------------------------------- behind a transcoder's renditions


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(tmp_path, monkeypatch)


@pytest.mark.parametrize("remedy", ["re-encode it", pk.PACKAGE_EXTRA])
def test_an_original_that_lost_a_stream_s_end_is_not_only_encoded_again(
    remedy: str, run: _Run,
) -> None:
    """The handoff's sound holds all the original does; the original says more."""
    lines = _held_lines((0, 100.0), (1, 60.0))
    run.fake("_source_packets", lambda _path, zero, of=None: of(lines, zero))
    probe = _probe(video=100, sound=[_stream(1, 100)], whole=100)
    with pytest.raises(pk.PackageError) as refused:
        run.check(probe, v0=100.0, a0=60.0, remedy=remedy)
    assert str(refused.value) == (
        "the package is shorter than its source: a0 (English sound) holds 60.0 s (the "
        "original's sound stream 1 (untagged) states 100.0 s and ends at 60.0 s): check or "
        f"replace the original, then {remedy}")


# ------------------------------------------------------------ real files


def _cut_at(path: Path, share: float) -> Path:
    os.truncate(path, int(path.stat().st_size * share))
    return path


def _front(tmp_path: Path, src: Path) -> Path:
    """An MP4 with its head at the front, so a cut leaves it readable."""
    out = tmp_path / "front.mp4"
    _ff("-i", src, "-c", "copy", "-movflags", "+faststart", out)
    return out


def _zeroed(path: Path, share: float) -> Path:
    """A file that was given its room and never all of its bytes."""
    data = path.read_bytes()
    keep = int(len(data) * share)
    path.write_bytes(data[:keep] + bytes(len(data) - keep))
    return path


DAMAGED = {
    # name: what makes it, and what the refusal says
    "held-mkv": (lambda d: _cut_at(_film(d / "f.mkv", 20, 20, HELD), 0.9),
                 r"a0 holds 10\.\d s of 20\.0 s \(the original's sound stream 1 \(untagged\) "
                 r"states 20\.0 s and ends at 10\.\d s\)"),
    "uneven-mkv": (lambda d: _cut_at(_film(d / "f.mkv", 40, 40, BURSTS), 0.95),
                   r"a0 holds 34\.\d s of 40\.0 s \(the original's sound stream 1 \(untagged\) "
                   r"states 40\.0 s"),
    "uneven-mp4": (lambda d: _cut_at(_front(d, _film(d / "f.mp4", 40, 40, BURSTS)), 0.95),
                   r"a0 holds 34\.\d s of 40\.0 s \(the original's sound stream 1 \(untagged\) "
                   r"states 40\.0 s"),
    # Its container's sizes are all right: the lengths alone tell.
    "zeroed-mkv": (lambda d: _zeroed(_film(d / "f.mkv", 20, 20, HELD), 0.9),
                   r"the original's sound stream 1 \(untagged\) states 20\.0 s and ends at 10"),
}


@REAL
@pytest.mark.parametrize("name", DAMAGED)
def test_a_film_that_lost_the_end_of_a_stream_is_refused_and_named(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    make, said = DAMAGED[name]
    with pytest.raises(pk.PackageError, match=said):
        _package(tmp_path, monkeypatch, make(tmp_path), None)


@REAL
@pytest.mark.parametrize("name", DAMAGED)
def test_what_a_transcoder_made_of_such_a_film_is_refused_too(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its handoff holds all the file does, so only the original tells."""
    src = DAMAGED[name][0](tmp_path)
    inbox = _handoff(tmp_path, src)
    with pytest.raises(pk.PackageError, match=r"the original's sound stream 1 \(untagged\) states "
                                              r".*: check or replace the original, then "
                                              r"re-encode it$"):
        _package(tmp_path, monkeypatch, src, inbox)


def _short_sound(path: Path, *codec: str) -> Path:
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=20", "-f", "lavfi", "-i",
        "sine=duration=12:sample_rate=48000", "-c:v", "libx264", "-preset", "ultrafast", "-c:a",
        "aac", *codec, path)
    return path


def _no_tags(tmp_path: Path) -> Path:
    """A whole Matroska file that states no stream's length, its sound short."""
    out = tmp_path / "bare.mkv"
    subprocess.run(["mkvmerge", "-q", "--disable-track-statistics-tags", "--no-global-tags",
                    "--no-track-tags", "-o", str(out),
                    str(_short_sound(tmp_path / "made.mkv"))], check=True)
    return out


def _end_trimmed(tmp_path: Path) -> Path:
    """An MP4 whose edit list ends both tracks at 9 s of 20: whole, and says so."""
    path = _film(tmp_path / "f.mp4")
    data = bytearray(path.read_bytes())
    at, tracks = 0, 0
    while (at := data.find(b"elst", at + 4)) >= 0:
        assert data[at + 4] == 0 and struct.unpack_from(">I", data, at + 8)[0] == 1
        struct.pack_into(">I", data, at + 12, 9000)        # in the movie's 1000 a second
        tracks += 1
    assert tracks == 2
    path.write_bytes(data)
    return path


WHOLE = {
    # name: what makes it, how long its picture and sound are shown
    "short-sound-mkv": (lambda d: _short_sound(d / "f.mkv"), 20.0, 12.0),
    "short-sound-mp4": (lambda d: _short_sound(d / "f.mp4"), 20.0, 12.0),
    "short-sound-avi": (lambda d: _short_sound(d / "f.avi", "-c:a", "libmp3lame"), 20.0, 12.0),
    "short-sound-no-tags": (_no_tags, 20.0, 12.0),
    # The last picture itself is shown for ten seconds, the sound goes on.
    "still-mp4": (lambda d: _film(d / "f.mp4", 20, 30, "lt(t,10)"), None, 30.0),
    "still-mkv": (lambda d: _film(d / "f.mkv", 20, 30, "lt(t,10)"), None, 30.0),
    # A copy keeps pictures past where the list ends them: the sound tells.
    "edit-list-ends-early": (_end_trimmed, None, 9.0),
}


@REAL
@pytest.mark.parametrize("how", ["as-it-is", "handoff"])
def test_a_part_of_a_film_that_kept_the_whole_one_s_tags_is_packaged(
    how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second half, by mkvmerge without its statistics: every stream keeps
    the DURATION of the whole film, and the second sound ends half way."""
    if shutil.which("mkvmerge") is None:
        pytest.skip("needs mkvmerge")
    made, part = tmp_path / "made.mkv", tmp_path / "part.mkv"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=40", "-f", "lavfi", "-i",
        "sine=duration=40:sample_rate=48000", "-f", "lavfi", "-i",
        "sine=frequency=660:duration=30:sample_rate=48000", "-map", "0:v", "-map", "1:a", "-map",
        "2:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac", made)
    subprocess.run(["mkvmerge", "-q", "--disable-track-statistics-tags", "--split",
                    "parts:00:00:20-00:00:40", "-o", str(part), str(made)], check=True)
    assert float(pk._ffprobe(part).audio[1]["tags"]["DURATION"].split(":")[-1]) > 25
    inbox = _handoff(tmp_path, part) if how == "handoff" else None
    _, root = _package(tmp_path, monkeypatch, part, inbox)
    assert hls.playlist_stats(root / "hls" / "a1" / "playlist.m3u8").duration < 11


@REAL
@pytest.mark.parametrize("how", ["as-it-is", "handoff"])
@pytest.mark.parametrize("name", WHOLE)
def test_a_whole_film_with_a_shorter_track_is_packaged(
    name: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if name == "short-sound-no-tags" and shutil.which("mkvmerge") is None:
        pytest.skip("needs mkvmerge")
    make, picture, sound = WHOLE[name]
    src = make(tmp_path)
    inbox = _handoff(tmp_path, src) if how == "handoff" else None
    _, root = _package(tmp_path, monkeypatch, src, inbox)
    got = {r: hls.playlist_stats(root / "hls" / r / "playlist.m3u8").duration
           for r in ("v0", "a0")}
    assert got["a0"] == pytest.approx(sound, abs=0.2)
    if picture is not None:
        assert got["v0"] == pytest.approx(picture, abs=0.2)
