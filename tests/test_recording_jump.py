"""A recording's clock jumps on for picture and sound: nothing is missing, and what is encoded
from it is shorter than the length such a file states."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_half_a_film import REAL
from test_healthy_lengths import _ff
from test_package_real import ITEM, _package
from test_short_rendition import _refused

from packager import hls
from packager import packager as pk


def _lines(kind: str, *packets: tuple[float, float]) -> list[str]:
    """ffprobe's listing of one stream: (decode time, presentation time)."""
    index = 0 if kind == "video" else 1
    return [f"codec_type={kind}|stream_index={index}|pts_time={shown}|dts_time={at}|flags=K_\n"
            for at, shown in packets]


def _heard(*times: float) -> list[str]:
    return _lines("audio", *((t, t) for t in times))


# The picture jumps 15 s after 3: the last picture decoded before is shown after.
PICTURE = _lines("video", (0, 0), (1, 1), (2, 2), (3, 18), (18, 19), (19, 20))


@pytest.mark.parametrize(("sound", "reaches"), [
    (_heard(0, 1, 2, 3, 18, 19, 20), 3.0),
    (_heard(*range(21)), 19.0),
    (_heard(0, 1, 2, 3, 33, 34, 35), 19.0),
    (_heard(*range(11), 25, 26, 27), 19.0),
    (_lines("subtitle", (0, 0), (3, 3), (18, 18)), 19.0),
    ([], 19.0),
], ids=["jumps-too", "goes-on", "jumps-by-more", "jumps-elsewhere", "no-sound", "alone"])
def test_a_picture_shown_after_a_jump_needs_a_sound_that_jumps_with_it(
    sound: list[str], reaches: float,
) -> None:
    listing = [*PICTURE, *sound]
    assert pk._reach(listing, 0.0, recording=True, handed_over=True)[0] == reaches


@pytest.mark.parametrize(("how", "reaches"), [
    ({"recording": True}, 19.0),        # packaged as it is, the picture is shown there
    ({"handed_over": True}, 20.0),      # any other file has one clock
], ids=["as-it-is", "not-a-recording"])
def test_only_what_is_made_of_a_recording_is_short_by_that_picture(
    how: dict, reaches: float,
) -> None:
    listing = [*PICTURE, *_heard(0, 1, 2, 3, 18, 19, 20)]
    assert pk._reach(listing, 0.0, **how)[0] == reaches


def _jumping(path: Path, *, sound: bool = True) -> Path:
    """20 s whose clock is moved on by 15 s at 10 s before the picture is coded, so the last
    picture of the old clock is shown in the new one; `sound` False: the picture's clock alone."""
    jumps = "setpts=PTS+gte(T\\,10)*15/TB"
    _ff("-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration=20,{jumps}",
        "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=20",
        *(["-af", f"a{jumps}"] if sound else []), "-fps_mode", "passthrough", "-enc_time_base:v",
        "1/25", "-c:v", "libx264", "-preset", "veryfast", "-bf", "2", "-c:a", "aac", str(path))
    return path


def _encoded(tmp_path: Path, src: Path, *, top: int | None = None) -> Path:
    """What a transcoder hands over of it: every picture on one even grid, cut after `top` s."""
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    _ff("-i", str(src), "-map", "0:v", "-map", "0:a", "-vf", "setpts=N/(25*TB)",
        *([] if top is None else ["-t", str(top)]), "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "copy", "-f", "matroska", str(inbox / "prepared.mkv"))
    return inbox


@REAL
def test_a_recording_whose_clock_jumps_is_packaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _jumping(tmp_path / "film.ts")
    assert pk._ffprobe(src).duration_ms > 34_000             # the jump is counted
    _, root = _package(tmp_path, monkeypatch, src, _encoded(tmp_path, src))
    for name in ("v0", "a0"):
        playlist = root / "hls" / name / "playlist.m3u8"
        assert hls.playlist_stats(playlist).duration == pytest.approx(20.0, abs=0.2), name


@REAL
def test_such_a_recording_with_its_end_missing_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _jumping(tmp_path / "film.ts")
    _refused(tmp_path, monkeypatch, src, _encoded(tmp_path, src, top=15),
             r"v0 \(180p\) holds 15\.\d s of (19\.9|20\.0) s")


@REAL
def test_a_picture_that_jumps_alone_is_not_taken_for_a_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _jumping(tmp_path / "film.ts", sound=False)
    _refused(tmp_path, monkeypatch, src, _encoded(tmp_path, src),
             r"v0 \(180p\) holds 20\.0 s of 3\d\.\d s")


@REAL
def test_a_whole_stream_copy_of_such_a_recording_lacks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transcoder's copy keeps the picture 15 s late. Held to that time, the
    whole copy would be recorded as lacking the end of its source."""
    src = _jumping(tmp_path / "film.ts")
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    _ff("-i", str(src), "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "matroska",
        str(inbox / "prepared.mkv"))
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": ITEM, "segmentSeconds": 6,
        "timestampOffset": -pk._ffprobe(src).start_time, "source": {},
        "video": [{"id": "v0", "file": "prepared.mkv", "encoder": "copy"}],
    }))
    lost: list = []
    held = pk._check_against_original
    monkeypatch.setattr(pk, "_check_against_original",
                        lambda *args: lost.append(held(*args)) or lost[-1])
    _package(tmp_path, monkeypatch, src, inbox)
    assert lost == [[]]


@REAL
def test_such_a_recording_packaged_as_it_is_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It shows one picture 15 s late, past where its sound ends."""
    with pytest.raises(pk.PackageError, match=r"v0 holds 2\d\.\d s of 3\d\.\d s"):
        _package(tmp_path, monkeypatch, _jumping(tmp_path / "film.ts"), None)
