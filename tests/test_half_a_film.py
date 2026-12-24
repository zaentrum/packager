"""A read that fails half-way through a film never makes a package of half of
it: ffmpeg's words are a wait after exit 0 too, and a package whose playlists
are shorter than its source is not done, whatever the tools said."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_package_real import _ffmpeg_major, _package
from test_tool_words import _says

from packager import packager as pk
from packager.machine import NotReady

REAL = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager"))
    or _ffmpeg_major() < 7,
    reason="needs ffmpeg/ffprobe >= 7 and shaka-packager on PATH",
)


@pytest.mark.parametrize("code", [0, 1], ids=["ends-well", "fails"])
def test_a_transmux_that_says_a_read_failed_is_waited_for(
    code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "film.mkv"
    src.write_bytes(b"x")
    _says(monkeypatch, code=code)
    with pytest.raises(NotReady, match="Read error"):
        pk._run_ffmpeg_capturing("transmux", ["ffmpeg", "-i", str(src), str(tmp_path / "t.mp4")])


def test_the_wait_is_for_the_files_the_run_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, src = tmp_path / "head.mkv", tmp_path / "film.mkv"
    _says(monkeypatch)
    seen: list[Path] = []
    monkeypatch.setattr("packager.machine.storage_fails", lambda path: seen.append(path))
    with pytest.raises(NotReady) as waits:
        pk._run_ffmpeg_capturing("transmux", ["ffmpeg", "-i", str(src), "-i", str(head), "out"])
    assert waits.value.still() is None and seen == [src, head]


# ------------------------------------------------- the package's own length

def _stream(index: int, seconds: object = None, *, start: str = "0.000000", **tags: str) -> dict:
    out: dict = {"index": index, "start_time": start, "tags": tags}
    if seconds is not None:
        out["duration"] = str(seconds)
    return out


def _probed(video: dict, *audio: dict, whole: float = 100.0) -> pk._Probe:
    return pk._Probe(container="matroska,webm", duration_ms=int(whole * 1000), video=video,
                     audio=list(audio), subtitles=[], video_index=video["index"],
                     start_time=0.0)


def _playlists(hls_dir: Path, **seconds: float) -> None:
    for name, length in seconds.items():
        (hls_dir / name).mkdir(parents=True)
        (hls_dir / name / "seg.m4s").write_bytes(b"x")
        (hls_dir / name / "playlist.m3u8").write_text(
            f"#EXTM3U\n#EXT-X-TARGETDURATION:200\n#EXTINF:{length:.3f},\nseg.m4s\n#EXT-X-ENDLIST\n")


def _holds(
    mp: pytest.MonkeyPatch, end: float, ends: dict[str, float] | None = None, **streams,
) -> list[float]:
    """The source's packets: the last ends at `end`, stream s<n> reaches so
    far, from the zero on or (a pair) from so long after it. A rendition's
    last packet is where its playlist says, or where `ends` puts it. Returns
    the zeros it was asked from."""
    asked: list[float] = []

    def packets(_path: Path, zero: float, _of):
        asked.append(zero)
        spans = {int(name[1:]): s if isinstance(s, tuple) else (0.0, s)
                 for name, s in streams.items()}
        return pk._Listed(reach={i: to for i, (_late, to) in spans.items()},
                          starts={i: zero + late for i, (late, _to) in spans.items()}, end=end)

    mp.setattr(pk, "_source_packets", packets)
    mp.setattr(pk, "_packaged_reach",
               lambda playlist, seconds: (ends or {}).get(playlist.parent.name, seconds))
    return asked


def _check(
    tmp_path: Path, probe: pk._Probe, zero: float = 0.0, *, original: str = "film.mkv",
    remedy: str = "re-encode it", **seconds: float,
) -> None:
    """v0 and the audio renditions a0.., a_n of the source's n-th audio track,
    all of a file film.mkv; `original` names the item's."""
    tmp_path.mkdir(exist_ok=True)
    src = tmp_path / "film.mkv"
    src.write_bytes(b"x")
    _playlists(tmp_path, **seconds)
    streams = [("v0", probe.video)] + [(f"a{n}", s) for n, s in enumerate(probe.audio)]
    pk._check_lengths(tmp_path, [(name, probe, s, src, zero) for name, s in streams],
                      tmp_path / original, remedy)


@pytest.mark.parametrize(("probe", "seconds", "zero"), [
    (_probed(_stream(0, 100), _stream(1, 100)), {"v0": 99.5, "a0": 99.9}, 0.0),
    (_probed(_stream(0, DURATION="00:01:40.000"), _stream(1, **{"DURATION-eng": "00:00:40.000"})),
     {"v0": 100.0, "a0": 40.0}, 0.0),
    # Sound before the first picture is not in the package.
    (_probed(_stream(0, 100, start="5.000000"), _stream(1, 105)), {"v0": 100.0, "a0": 100.0},
     5.0),
    (_probed(_stream(0, 100, start="3600.000000"), _stream(1, 100, start="3600.000000")),
     {"v0": 100.0, "a0": 100.0}, 3600.0),
    # No length of the stream's own: the file's.
    (_probed(_stream(0), whole=100), {"v0": 99.5}, 0.0),
    (_probed(_stream(0), whole=0), {"v0": 30.0}, 0.0),
], ids=["own", "tags", "sound-first", "late-clock", "file", "unknown"])
def test_a_package_as_long_as_its_source_says_is_not_looked_into(
    probe: pk._Probe, seconds: dict[str, float], zero: float, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _holds(monkeypatch, 0.0)
    _check(tmp_path, probe, zero, **seconds)
    assert asked == []


@pytest.mark.parametrize(("probe", "seconds", "holds", "ends"), [
    # A track that starts late, its length counted from 0; a tag a cut left
    # stale; a track no tag describes, shorter than the file.
    (_probed(_stream(0, 100), _stream(1, DURATION="00:01:40.000")), {"v0": 100.0, "a0": 93.0},
     {"s0": 100.0, "s1": (7.0, 100.0)}, {"a0": 100.0}),
    (_probed(_stream(0, **{"DURATION-eng": "00:05:00.000"})), {"v0": 100.0}, {"s0": 100.0}, {}),
    (_probed(_stream(0, 100), _stream(1)), {"v0": 100.0, "a0": 12.0},
     {"s0": 100.0, "s1": 12.0}, {}),
], ids=["late-track", "stale-tag", "short-track"])
def test_a_shorter_rendition_of_all_its_source_holds_is_done(
    probe: pk._Probe, seconds: dict[str, float], holds: dict, ends: dict[str, float],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch, 100.0, ends, **holds)
    _check(tmp_path, probe, **seconds)


@pytest.mark.parametrize(("sound", "seconds", "ends"), [
    ((7.0, 100.0), 80.0, 100.0),        # ends where it should, and lacks its start or middle
    ((7.0, 100.0), 93.0, 90.0),         # as long as it should be, and ends early
], ids=["too-little", "ends-early"])
def test_a_rendition_has_to_be_as_long_as_its_stream_and_end_where_it_does(
    sound: tuple, seconds: float, ends: float, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch, 100.0, {"a0": ends}, s0=100.0, s1=sound)
    with pytest.raises(pk.PackageError, match=r"a0 holds \d+\.0 s of 100\.0 s"):
        _check(tmp_path, _probed(_stream(0, 100), _stream(1, 100)), v0=100.0, a0=seconds)


def test_a_file_s_length_is_counted_from_what_it_holds_before_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Matroska copy of an edit-listed MP4 says 101 s and ends at 100."""
    _holds(monkeypatch, 100.0, s0=100.0)
    packets = pk._source_packets
    monkeypatch.setattr(pk, "_source_packets",
                        lambda *args: replace(packets(*args), first=-1.5))
    _check(tmp_path, _probed(_stream(0, 101.5), whole=101.5), v0=100.0)


@pytest.mark.parametrize(("original", "remedy", "said"), [
    ("other.mp4", "re-encode it", "re-encode it"),
    ("other.mp4", pk.PACKAGE_EXTRA, "package the extra again (packageExtra)"),
    ("film.mkv", "re-encode it", "check or replace the original, then package it again"),
    ("film.mkv", pk.PACKAGE_EXTRA,
     "check or replace the original, then package the extra again (packageExtra)"),
], ids=["encoded", "encoded-extra", "original", "original-extra"])
def test_a_refused_step_says_what_to_do(
    original: str, remedy: str, said: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file of the transcoder's is made again; the original is looked at."""
    _holds(monkeypatch, 100.0, s0=100.0)
    with pytest.raises(pk.PackageError) as refused:
        _check(tmp_path, _probed(_stream(0, 100)), original=original, remedy=remedy, v0=50.0)
    assert str(refused.value) == (
        f"the package is shorter than its source: v0 holds 50.0 s of 100.0 s: {said}")


def test_a_listing_that_fails_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fails(args, **kwargs):
        raise subprocess.CalledProcessError(1, args, stderr="Invalid data found")

    monkeypatch.setattr(subprocess, "run", fails)
    with pytest.raises(pk.PackageError, match=r"packets can't be read: .*Invalid data found.*: "
                                              r"re-encode it$"):
        _check(tmp_path, _probed(_stream(0, 100)), original="other.mp4", v0=50.0)


def test_a_listing_that_runs_out_of_its_time_is_made_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tries: list[int] = []

    def slow(args, **kwargs):
        tries.append(1)
        raise subprocess.TimeoutExpired(args, 3600)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(NotReady, match="check the original and its storage") as waited:
        _check(tmp_path, _probed(_stream(0, 100)), v0=50.0)
    assert waited.value.slow and len(tries) == 1


@pytest.mark.parametrize(("seconds", "holds", "end", "names"), [
    ({"v0": 50.0, "a0": 100.0}, {"s0": 100.0, "s1": 100.0}, 100.0, "v0"),
    ({"v0": 100.0, "a0": 50.0}, {"s0": 100.0, "s1": 100.0}, 100.0, "a0"),
    # The file ends early: what it holds is all packaged, and is half.
    ({"v0": 50.0, "a0": 50.0}, {"s0": 50.0, "s1": 50.0}, 50.0, "v0"),
], ids=["picture", "sound", "the-file"])
def test_a_package_shorter_than_its_source_is_refused(
    seconds: dict[str, float], holds: dict[str, float], end: float, names: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch, end, **holds)
    with pytest.raises(pk.PackageError, match=f"shorter than its source: {names} .* of 100.0 s"):
        _check(tmp_path, _probed(_stream(0, 100), _stream(1, 100)), **seconds)


@pytest.mark.parametrize(("end", "refused"), [(3650.0, True), (3700.0, False)],
                         ids=["ends-early", "all-there"])
def test_a_recording_s_length_counts_from_its_first_time(
    end: float, refused: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = replace(_probed(_stream(0, 100, start="3600.000000")), container="mpegts",
                    start_time=3600.0)
    _holds(monkeypatch, end, s0=50.0)
    if not refused:
        return _check(tmp_path, probe, 3600.0, v0=50.0)
    with pytest.raises(pk.PackageError, match="shorter than its source"):
        _check(tmp_path, probe, 3600.0, v0=50.0)


def test_what_a_long_film_may_lack_grows_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch, 36000.0, s0=36000.0)
    _check(tmp_path / "a", _probed(_stream(0, 36000), whole=36000), v0=35993.0)
    with pytest.raises(pk.PackageError, match="shorter than its source"):
        _check(tmp_path / "b", _probed(_stream(0, 36000), whole=36000), v0=35992.0)


def test_a_short_package_of_a_storage_that_fails_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _holds(monkeypatch, 100.0, s0=100.0)
    monkeypatch.setattr(pk, "storage_fails", lambda path: f"Input/output error: {path}")
    with pytest.raises(NotReady, match="shorter than its source"):
        _check(tmp_path, _probed(_stream(0, 100)), v0=50.0)


def test_each_rendition_is_held_against_what_it_is_made_of(tmp_path: Path) -> None:
    """A rung against its own file, from its own first picture or the
    contract's offset; the sound against the primary's."""
    top = _probed(_stream(0, 100, start="5.000000"), _stream(1, 105))
    low = _probed(_stream(0, 100, start="2.000000"))
    videos = [SimpleNamespace(rung=SimpleNamespace(id="v0", path=tmp_path / "a",
                                                   timeline="normalize"), probe=top),
              SimpleNamespace(rung=SimpleNamespace(id="v1", path=tmp_path / "b",
                                                   timeline="offset"), probe=low)]
    got = pk._as_packaged(videos, [{"id": "a0", "idx": 0}], 7.0)
    assert got == [("v0", top, top.video, tmp_path / "a", 5.0),
                   ("v1", low, low.video, tmp_path / "b", -7.0),
                   ("a0", top, top.audio[0], tmp_path / "a", 5.0)]


def _lists(mp: pytest.MonkeyPatch, packets: str) -> None:
    """ffprobe's listing, into the file the run gives it."""
    def run(args, **kwargs):
        kwargs["stdout"].write(packets)
        return subprocess.CompletedProcess(args, 0, None, "")

    mp.setattr(subprocess, "run", run)


def test_the_packets_of_a_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    said = "".join(f"stream_index={i}|pts_time={t}|duration_time={d}\n" for i, t, d in [
        (0, "5.000000", "1.000000"), (0, "6.000000", "1.000000"),
        (1, "0.000000", "1.000000"), (1, "4.500000", "1.000000"),
        (2, "5.000000", "N/A"), (2, "5.250000", "N/A"), (2, "5.500000", "N/A"),
        (3, "5.000000", "1.000000"), (3, "10.000000", "1.000000"),        # a hole of 4 s
        (4, "5.000000", "0.250000"), (4, "5.750000", "0.250000"),         # pictures
        (4, "5.250000", "0.250000"), (4, "5.500000", "0.250000"),         # out of order
        (5, "N/A", "1.000000")])
    _lists(monkeypatch, said)
    listed = pk._source_packets(tmp_path / "film.mkv", 5.0,
                                partial(pk._listed, recording=False))
    assert listed.end == 11.0
    assert listed.starts == {0: 5.0, 1: 0.0, 2: 5.0, 3: 5.0, 4: 5.0}
    assert listed.reach[0] == 1.0 and listed.reach[3] == 5.0


@pytest.mark.parametrize(("flags", "first"), [("K__", -1.5), ("KD_", 0.0)],
                         ids=["copied", "hidden"])
def test_a_file_s_length_counts_from_a_packet_before_0_that_is_shown(
    flags: str, first: float,
) -> None:
    """A Matroska copy of what an MP4's edit list hid holds it and counts it in
    its length; the MP4 itself does not."""
    lines = [f"stream_index=0|pts_time=-1.5|duration_time=0.5|flags={flags}\n",
             "stream_index=0|pts_time=9.0|duration_time=0.5|flags=K__\n"]
    listed = pk._listed(lines, 0.0, recording=False)
    assert (listed.first, listed.end) == (first, 9.5)


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True)


def _video(seconds: int) -> list[str]:
    return ["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={seconds}"]


def _sound(seconds: int) -> list[str]:
    return ["-f", "lavfi", "-i", f"sine=duration={seconds}"]


X264 = ["-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a", "aac"]


@REAL
@pytest.mark.parametrize(("name", "inputs"), [
    ("sound-longer.mkv", [*_video(8), *_sound(14)]),
    ("sound-shorter.mkv", [*_video(14), *_sound(5)]),
    ("sound-late.mkv", [*_video(12), "-itsoffset", "4", *_sound(8)]),
    ("picture-late.mp4", ["-itsoffset", "3", *_video(9), *_sound(12)]),
    ("broadcast.ts", [*_video(12), *_sound(12)]),
], ids=lambda v: v if isinstance(v, str) else "")
def test_a_healthy_file_is_packaged(
    name: str, inputs: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / name
    _ff(*inputs, *X264, str(src))
    _package(tmp_path, monkeypatch, src, None)


@REAL
def test_an_mp4_with_an_edit_list_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    long, src = tmp_path / "long.mp4", tmp_path / "cut.mp4"
    _ff(*_video(20), *_sound(20), *X264, str(long))
    _ff("-ss", "5.3", "-i", str(long), "-c", "copy", str(src))
    _package(tmp_path, monkeypatch, src, None)


@REAL
def test_a_recording_that_starts_between_two_key_frames_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The picture of the first four seconds can't be copied: no key frame."""
    whole, src = tmp_path / "whole.ts", tmp_path / "recording.ts"
    _ff(*_video(20), *_sound(20), "-c:v", "libx264", "-preset", "ultrafast", "-g", "125",
        "-c:a", "aac", str(whole))
    data = whole.read_bytes()
    src.write_bytes(data[188 * (len(data) // 188 // 20):])      # a twentieth is gone
    _package(tmp_path, monkeypatch, src, None)


@REAL
def test_a_film_whose_file_ends_early_is_not_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Half of the file is gone; its header still tells the whole length, and
    ffmpeg ends at 0 without a word of the storage."""
    src = tmp_path / "film.mkv"
    _ff(*_video(30), *_sound(30), *X264, str(src))
    os.truncate(src, src.stat().st_size // 2)
    with pytest.raises(pk.PackageError, match="shorter than its source"):
        _package(tmp_path, monkeypatch, src, None)


def test_a_lower_rung_is_measured_against_its_own_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    looked: list[Path] = []

    def packets(path: Path, _zero: float, _of):
        looked.append(path)
        return pk._Listed(reach={0: 100.0}, end=100.0)

    monkeypatch.setattr(pk, "_source_packets", packets)
    monkeypatch.setattr(pk, "_packaged_reach", lambda _playlist, seconds: seconds)
    whole, rung = _probed(_stream(0, 100)), _probed(_stream(0, 60), whole=60)
    top, low = tmp_path / "film.mkv", tmp_path / "v1.mkv"
    _playlists(tmp_path, v0=100.0, v1=60.0)
    pk._check_lengths(tmp_path, [("v0", whole, whole.video, top, 0.0),
                                 ("v1", rung, rung.video, low, 0.0)], top, "re-encode it")
    assert looked == []
    longer = replace(rung, duration_ms=100_000, video=_stream(0, 100))
    with pytest.raises(pk.PackageError, match="v1 "):
        pk._check_lengths(tmp_path, [("v1", longer, longer.video, low, 0.0)], top,
                          "re-encode it")
    assert looked == [low]
