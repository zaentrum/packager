"""Healthy films whose lengths a header or a playlist gets wrong are packaged:
an MP4 cut by an edit list, a picture held for long, pictures at uneven times.
Every quality of a title is then as long as the others, and each playlist says
where its segments are. A package that lacks a part of its film is still
refused."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from test_half_a_film import REAL
from test_package_real import ITEM, _package, _segment_starts

from packager import hls
from packager import packager as pk

# Pictures decoded out of their order: a decode time then lags the time to show.
FILM = ["-c:v", "libx264", "-preset", "ultrafast", "-bf", "3", "-g", "50", "-c:a", "aac"]


def _ff(*args: object) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    *map(str, args)], check=True)


def _film(path: Path, picture: int = 20, sound: int = 20, *pictures: str) -> Path:
    """`pictures`: a select expression, the times of what it keeps unchanged."""
    keep = ["-vf", f"select='{pictures[0]}'", "-fps_mode", "vfr"] if pictures else []
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={picture}",
        "-f", "lavfi", "-i", f"sine=duration={sound}:sample_rate=48000", *keep, *FILM, path)
    return path


def _cut(tmp_path: Path, *to: str) -> Path:
    """An MP4 cut between two key frames, without an encode: what comes before
    the cut stays in the file, and an edit list hides it. Its pictures are
    decoded in their order, so a copy keeps the list (test_cut_start_real.py
    has one whose pictures are not)."""
    whole, out = tmp_path / "whole.mp4", tmp_path / "cut.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=20",
        "-f", "lavfi", "-i", "sine=duration=20:sample_rate=48000", *FILM, "-bf", "0", whole)
    _ff("-ss", "5.3", "-i", whole, *to, "-c", "copy", out)
    listed = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=flags", "-of",
                             "csv=p=0", str(out)], capture_output=True, text=True, check=True)
    assert any("D" in line for line in listed.stdout.splitlines()), "nothing is hidden"
    return out


def _handoff(
    tmp_path: Path, src: Path, *cut: str, keep: str = "", times: tuple[str, ...] = (),
) -> Path:
    """What a transcoder hands over of `src`: v0 with the sound, and a lower
    rung, pictures decoded out of their order. `cut` ("v" or "a") names a
    track that holds only what `keep` selects, closed up. `times`: how v0's
    file is written."""
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    encode = ["-c:v", "libx264", "-preset", "ultrafast", "-bf", "3", "-fps_mode", "passthrough",
              "-enc_time_base:v", "demux", "-force_key_frames", "expr:gte(t,n_forced*6)"]
    picture = ["-vf", f"select='{keep}',setpts=N/25/TB"] if "v" in cut else []
    sound = (["-af", f"aselect='{keep}',asetpts=N/SR/TB", "-c:a", "aac"] if "a" in cut
             else ["-c:a", "copy"])
    _ff("-i", src, "-map", "0:v", "-map", "0:a", *picture, *encode, *sound, *times, "-f",
        "matroska", inbox / "prepared.mkv")
    lower = ["-vf", f"select='{keep}',setpts=N/25/TB,scale=160:90" if "v" in cut
             else "scale=160:90"]
    _ff("-i", src, "-map", "0:v", *lower, *encode, "-an", "-f", "matroska", inbox / "v1.mkv")
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": ITEM, "segmentSeconds": 6, "timestampOffset": 0.0,
        "source": {},
        "video": [{"id": "v0", "file": "prepared.mkv", "encoder": "libx264"},
                  {"id": "v1", "file": "v1.mkv", "encoder": "libx264"}],
    }))
    return inbox


BURSTS = "lt(mod(t,10),2)+eq(mod(n,75),0)"      # two seconds of pictures, then one every three
HELD = "lt(t,10)+eq(n,499)"                     # ten seconds, then the last picture of twenty
HEALTHY = {
    # name: the original, and how long its picture and sound are shown
    "start-cut-mp4": (lambda d: _cut(d), 14.7, 14.7),
    "both-ends-cut-mp4": (lambda d: _cut(d, "-t", "9"), 9.0, 9.0),
    "held-mp4": (lambda d: _film(d / "f.mp4", 20, 30, HELD), 20.0, 30.0),
    "uneven-mp4": (lambda d: _film(d / "f.mp4", 40, 40, BURSTS), 39.0, 40.0),
    "held-mkv": (lambda d: _film(d / "f.mkv", 20, 30, HELD), 20.0, 30.0),
    "uneven-mkv": (lambda d: _film(d / "f.mkv", 40, 40, BURSTS), 39.0, 40.0),
}


def _sound_times(path: Path) -> tuple[float, float]:
    """The first and the last moment of a file's sound."""
    listed = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "packet=pts_time,duration_time", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True)
    spans = [[float(x) for x in line.split(",")[:2]] for line in listed.stdout.split()]
    return min(at for at, _ in spans), max(at + lasts for at, lasts in spans)


# A handoff's sound holds what an edit list hid. ffmpeg 7.1 moves it up to 0,
# the picture with it; told not to (as later versions do by themselves), it
# stays before 0.
KEPT_HIDDEN = "hidden-before-0"
CASES = [(name, how) for name in HEALTHY for how in ("handoff", "as-it-is")]
CASES += [(name, KEPT_HIDDEN) for name in ("start-cut-mp4", "both-ends-cut-mp4")]


@REAL
@pytest.mark.parametrize(("name", "how"), CASES, ids=[f"{n}-{h}" for n, h in CASES])
def test_a_healthy_film_is_packaged_and_its_playlists_say_where_it_is(
    name: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    make, picture, sound = HEALTHY[name]
    src = make(tmp_path)
    inbox = None
    if how != "as-it-is":
        times = ("-avoid_negative_ts", "disabled") if how == KEPT_HIDDEN else ()
        inbox = _handoff(tmp_path, src, times=times)
        # The package holds the sound it is handed, from 0 on.
        first, sound = _sound_times(inbox / "prepared.mkv")
        assert how != KEPT_HIDDEN or first < -0.5
    _, root = _package(tmp_path, monkeypatch, src, inbox)
    rungs = ["v0", "v1"] if inbox else ["v0"]
    lengths = {r: hls.playlist_stats(root / "hls" / r / "playlist.m3u8").duration for r in rungs}
    for rung, length in lengths.items():
        assert length == pytest.approx(picture, abs=0.2), rung
        # A player finds a place by the durations before a segment.
        playlist = root / "hls" / rung / "playlist.m3u8"
        said = [float(x.split(":")[1].rstrip(",")) for x in playlist.read_text().splitlines()
                if x.startswith("#EXTINF")]
        # (a key picture an edit list hides is before the start)
        starts = [max(s, 0.0) for s in _segment_starts(root / "hls" / rung)]
        assert [sum(said[:n]) for n in range(len(said))] == pytest.approx(
            [s - starts[0] for s in starts], abs=0.2), rung
    assert max(lengths.values()) - min(lengths.values()) < 0.1         # as long as each other
    assert hls.playlist_stats(root / "hls" / "a0" / "playlist.m3u8").duration == pytest.approx(
        sound, abs=0.2)


ORIGINALS = {
    "edit-list-mp4": lambda d: _cut(d),
    "mp4": lambda d: _film(d / "f.mp4"),
    "mkv": lambda d: _film(d / "f.mkv"),
}


@REAL
@pytest.mark.parametrize("track", ["v", "a"], ids=["picture", "sound"])
@pytest.mark.parametrize("keep", ["gt(t,5)", "lt(t,5)+gt(t,10)", "lt(t,9)"],
                         ids=["start", "middle", "end"])
@pytest.mark.parametrize("original", ORIGINALS)
def test_a_handoff_that_lacks_a_part_is_refused(
    original: str, keep: str, track: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = ORIGINALS[original](tmp_path)
    inbox = _handoff(tmp_path, src, track, keep=keep)
    named = r"v0 \(180p\)" if track == "v" else r"a0 \(untagged sound\)"
    with pytest.raises(pk.PackageError,
                       match=rf"{named} holds \d+\.\d s of \d+\.\d s: re-encode it$"):
        _package(tmp_path, monkeypatch, src, inbox)


@REAL
@pytest.mark.parametrize("original", ORIGINALS)
def test_an_original_cut_off_is_refused_and_names_what_to_do(
    original: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its header, at the front, still tells the whole length; packaged as it
    is, only this holds it."""
    src = ORIGINALS[original](tmp_path)
    if src.suffix == ".mp4":
        front = tmp_path / "front.mp4"
        _ff("-i", src, "-c", "copy", "-movflags", "+faststart", front)
        src = front
    os.truncate(src, src.stat().st_size * 2 // 3)
    with pytest.raises(pk.PackageError, match="shorter than its source.*: check or replace the "
                                              "original, then package it again"):
        _package(tmp_path, monkeypatch, src, None)
