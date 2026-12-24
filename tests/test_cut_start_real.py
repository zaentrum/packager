"""An MP4 whose start was cut off without converting it, its pictures decoded
out of their order (B-frames) and copied into the package.

It keeps the whole group of pictures the cut falls into, and its edit list
hides those before the cut. The package holds them too, to decode the ones
after, but hides nothing by a list: each gets one tick of time directly before
the first picture of the cut. A player that drops a picture hidden by a list
drops the ones up to the next key picture with it, so what follows the cut
would be lost. Every flash, beep and caption of what the file shows is where a
player of the file has it: at its time in the uncut clip less the cut, as
ffmpeg presents the package (its edit lists applied).

The uncut clip flashes a white frame, beeps and starts a caption at the same
instants, one of them inside the group but before the cut, and has a key
picture every two seconds."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

import pytest
from test_av_sync_real import _beeps, _flashes, _joined
from test_half_a_film import REAL
from test_package_real import ITEM, _package, _segment_starts

from packager import packager as pk

FPS = 25
SECONDS = 12
CUT = 5.0                                   # inside the group of pictures from 4 s
FLASHES = (20, 115, 137, 190, 262)          # picture numbers; 115 (4.6 s) is hidden at CUT
WITHIN = 0.005                              # a frame is 40 ms
BRIEF = 0.001                               # all the hidden pictures together, at the start
H264 = ("-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "50", "-keyint_min", "50",
        "-sc_threshold", "0", "-pix_fmt", "yuv420p")
# Nine pictures decoded out of their order at a time, some on others of them.
DEEP = ("-c:v", "libx264", "-preset", "veryfast", "-bf", "8", "-b_strategy", "0", "-g", "50",
        "-keyint_min", "50", "-sc_threshold", "0", "-pix_fmt", "yuv420p")
HEVC = ("-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
        "keyint=50:min-keyint=50:scenecut=0:bframes=3:log-level=error", "-tag:v", "hvc1",
        "-pix_fmt", "yuv420p")


def _ff(*args: object) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    *map(str, args)], check=True, stdin=subprocess.DEVNULL)


def _has_x265() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    return "libx265" in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                                       text=True, stdin=subprocess.DEVNULL).stdout


def _whole(path: Path, picture: tuple[str, ...] = H264,
           sound: tuple[str, ...] = ("-c:a", "aac")) -> Path:
    """The uncut clip, its captions among it."""
    at = [n / FPS for n in FLASHES]
    flash = "+".join(f"eq(n\\,{n})" for n in FLASHES)
    on = "+".join(f"gte(t\\,{t})*lt(t\\,{t + 0.04})" for t in at)
    tone = f"0.5*sin(2*PI*1000*t)*({on})"
    captions = path.with_suffix(".srt")
    captions.write_text("".join(
        f"{i}\n00:00:{int(t):02d},{round(t % 1 * 1000):03d} --> "
        f"00:00:{int(t + 0.5):02d},{round((t + 0.5) % 1 * 1000):03d}\nflash {i}\n\n"
        for i, t in enumerate(at, 1)))
    _ff("-f", "lavfi", "-i",
        f"color=c=gray:s=320x180:r={FPS}:d={SECONDS},format=yuv420p,"
        f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:enable='{flash}'",
        "-f", "lavfi", "-i", f"aevalsrc=exprs='{tone}|{tone}':s=48000:d={SECONDS}",
        "-i", captions, "-map", "0:v", "-map", "1:a", "-map", "2", *picture, *sound,
        "-c:s", "mov_text", path)
    return path


def _cut(whole: Path, at: float = CUT, *to: object) -> Path:
    """`whole` with its start cut off at `at`, nothing converted."""
    out = whole.with_name(f"cut-of-{whole.name}")
    _ff("-ss", at, *to, "-i", whole, "-map", "0", "-c", "copy", out)
    return out


def _video_packets(path: Path) -> list[tuple[float, float, str]]:
    """(presented, decoded, flags) of every picture as ffmpeg reads the file."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "packet=pts_time,dts_time,flags", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True).stdout
    return [(float(p), float(d), f) for p, d, f, *_ in (x.split(",") for x in out.split())]


def _shaped(cut: Path) -> Path:
    """The shape this is about: pictures hidden, the first one presented later
    than it is decoded."""
    first, *rest = _video_packets(cut)
    assert "D" in first[2] and first[0] < 0 and first[0] > first[1], first
    assert any("D" not in flags for _, _, flags in rest)
    return cut


def _extinf(playlist: Path) -> list[float]:
    return [float(x.split(":")[1].rstrip(",")) for x in playlist.read_text().splitlines()
            if x.startswith("#EXTINF")]


def _cues(vtt: Path) -> list[tuple[float, float]]:
    def seconds(stamp: str) -> float:
        parts = stamp.split(":")
        return sum(float(p) * 60 ** i for i, p in enumerate(reversed(parts)))

    return [tuple(seconds(s.split()[0]) for s in line.split(" --> "))
            for line in vtt.read_text().splitlines() if " --> " in line]


def _holds_its_places(root: Path, at: float, until: float = SECONDS) -> list[str]:
    """The package in `root` of a clip cut at `at` (to `until`): every rendition
    shows, sounds and says what the clip holds there, at its time less `at`,
    and gives nothing from before the cut any time. Returns the video
    renditions."""
    shown = [n / FPS - at for n in FLASHES if at <= n / FPS < until - 0.1]
    assert shown, "no flash to measure by"
    renditions = sorted(p.name for p in (root / "hls").iterdir() if p.is_dir())
    videos = [r for r in renditions if r.startswith("v")]
    for name in videos:
        times = _flashes(_joined(root / "hls" / name))
        # A flash from before the cut passes in the first millisecond.
        assert [t for t in times if t >= BRIEF] == pytest.approx(shown, abs=WITHIN), name
        playlist = root / "hls" / name / "playlist.m3u8"
        assert sum(_extinf(playlist)) == pytest.approx(until - at, abs=0.1), name
        keys = playlist.with_name("iframes.m3u8")
        assert sum(_extinf(keys)) == pytest.approx(sum(_extinf(playlist)), abs=0.001), name
    for name in (r for r in renditions if r.startswith("a")):
        assert _beeps(_joined(root / "hls" / name)) == pytest.approx(shown, abs=WITHIN), name
        assert sum(_extinf(root / "hls" / name / "playlist.m3u8")) == pytest.approx(
            until - at, abs=0.1), name
    cues = _cues(root / "subs" / "0.vtt")
    starts = [start for start, _ in cues]
    # A caption over the cut is shown from 0 to its end.
    over = [t + 0.5 - at for t in (n / FPS for n in FLASHES) if t < at < t + 0.5]
    assert starts == pytest.approx([0.0] * len(over) + shown, abs=WITHIN), cues
    assert [end for _, end in cues[:len(over)]] == pytest.approx(over, abs=WITHIN), cues
    return videos


def _among(cut: Path) -> bool:
    """Whether a picture the file shows is decoded among those it hides."""
    hidden = ["D" in flags for _, _, flags in _video_packets(cut)]
    return False in hidden[:len(hidden) - hidden[::-1].index(True)]


AAC = ("-c:a", "aac")
AC3 = ("-c:a", "ac3", "-ac", "6", "-b:a", "448k")


@REAL
@pytest.mark.parametrize(("at", "until", "picture", "sound", "among"), [
    pytest.param(CUT, SECONDS, H264, AAC, False, id="h264"),
    pytest.param(CUT, 9.0, H264, AAC, False, id="both-ends"),
    pytest.param(4.8, SECONDS, H264, AAC, False, id="over-a-caption"),
    pytest.param(5.92, SECONDS, H264, AAC, False, id="most-of-a-group-hidden"),
    pytest.param(5.04, SECONDS, H264, AAC, True, id="shown-among-the-hidden"),
    pytest.param(CUT, SECONDS, DEEP, AAC, True, id="deep-reordering"),
    pytest.param(CUT, SECONDS, H264, AC3, False, id="ac3-surround"),
    pytest.param(CUT, SECONDS, HEVC, AAC, False, id="hevc",
                 marks=pytest.mark.skipif(not _has_x265(), reason="needs libx265")),
])
def test_a_cut_mp4_with_b_pictures_is_packaged_and_holds_its_places(
    at: float, until: float, picture: tuple[str, ...], sound: tuple[str, ...], among: bool,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = _whole(tmp_path / "whole.mp4", picture, sound)
    src = _shaped(_cut(whole, at, *(() if until == SECONDS else ("-to", until))))
    assert not among or _among(src)
    _, root = _package(tmp_path, monkeypatch, src, None,
                       surround_codec="eac3" if "ac3" in sound else "off")

    assert _holds_its_places(root, at, until) == ["v0"]
    # Every picture of the file is there and none is hidden: those from before
    # the cut have the first millisecond among them, then the cut's first one.
    before = sum("D" in flags for _, _, flags in _video_packets(src))
    held = _video_packets(_joined(root / "hls" / "v0"))
    assert len(held) == len(_video_packets(src))
    assert not any("D" in flags for _, _, flags in held)
    assert all(decoded <= shown for shown, decoded, _ in held)
    times = sorted(shown for shown, _, _ in held)
    assert len(set(times)) == len(times)
    # The key picture, decoded first, is presented first: else a player drops
    # its group. (An open group's, HEVC's here, has a picture before it in the
    # file.)
    assert held[0][0] == times[0]
    assert times[0] >= 0 and times[before] < BRIEF
    assert times[before + 1] == pytest.approx(1 / FPS, abs=WITHIN)
    # And to decode at: only a hidden one is over in less than a picture's time.
    decoded = [at for _, at, _ in held]
    assert sum(b - a < BRIEF for a, b in pairwise(decoded)) == before


def _handoff(tmp_path: Path, src: Path) -> Path:
    """What the transcoder hands over of a source whose picture it copies: v0
    the original itself, a lower rung it encoded, which starts at the cut and
    has its key pictures where the original has them."""
    inbox = tmp_path / "_inbox" / ITEM
    inbox.mkdir(parents=True)
    keys = ",".join(f"{t:.2f}" for t in (0.0, 1.0, 3.0, 5.0))       # the original's, after CUT
    _ff("-i", src, "-map", "0:v", "-vf", "scale=160:90", "-c:v", "libx264", "-preset",
        "ultrafast", "-bf", "2", "-g", "250", "-sc_threshold", "0", "-force_key_frames", keys,
        "-an", "-sn", "-f", "matroska", inbox / "v1.mkv")
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": ITEM, "segmentSeconds": 6, "keyframes": "source",
        "timestampOffset": -0.0, "source": {},
        "video": [{"id": "v0", "label": "source", "file": None, "mode": "copy", "encoder": "copy"},
                  {"id": "v1", "label": "90p", "file": "v1.mkv", "mode": "encode",
                   "encoder": "libx264"}]}))
    return inbox


@REAL
def test_on_a_handoff_every_quality_starts_at_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _shaped(_cut(_whole(tmp_path / "whole.mp4")))
    _, root = _package(tmp_path, monkeypatch, src, _handoff(tmp_path, src))

    assert _holds_its_places(root, CUT) == ["v0", "v1"]
    top, lower = (root / "hls" / r for r in ("v0", "v1"))
    assert _extinf(top / "playlist.m3u8") == _extinf(lower / "playlist.m3u8")
    # Every segment after the first begins at the same instant in both.
    assert _segment_starts(top)[1:] == pytest.approx(_segment_starts(lower)[1:], abs=WITHIN)


@REAL
def test_a_subtitle_file_beside_a_cut_mp4_counts_from_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _shaped(_cut(_whole(tmp_path / "whole.mp4")))
    beside = tmp_path / "cut.de.srt"
    beside.write_text("1\n00:00:00,480 --> 00:00:00,980\nflash\n")
    _, root = _package(tmp_path, monkeypatch, src, None, item={"subtitle_files": [
        {"path": str(beside), "language": "ger"}]})

    assert _cues(root / "subs" / "1.vtt") == [(0.48, 0.98)]


@REAL
def test_a_cut_file_alone_is_read_as_one(tmp_path: Path) -> None:
    """Every other original is copied and read as before: nothing is added to
    its commands."""
    whole = _whole(tmp_path / "whole.mp4")
    cut = _cut(whole)
    in_order = _cut(_whole(tmp_path / "bf0.mp4", (*H264, "-bf", "0")))
    matroska, stream = tmp_path / "cut.mkv", tmp_path / "cut.ts"
    _ff("-ss", CUT, "-i", whole, "-map", "0:v", "-map", "0:a", "-c", "copy", matroska)
    _ff("-ss", CUT, "-i", whole, "-map", "0:v", "-map", "0:a", "-c", "copy", stream)
    found = {path.name: bool(pk._hidden_start(path, pk._ffprobe(path), 0.0))
             for path in (whole, cut, in_order, matroska, stream)}
    assert found == {"whole.mp4": False, "cut-of-whole.mp4": True, "cut-of-bf0.mp4": False,
                     "cut.mkv": False, "cut.ts": False}
    # A package's 0 before the first picture leaves it presented after 0.
    assert not pk._hidden_start(cut, pk._ffprobe(cut), -1.04)


def test_only_a_hidden_start_adds_to_a_copy() -> None:
    annex_b = ["-bsf:v", "hevc_mp4toannexb"]
    for hevc in ([], annex_b):
        assert pk._video_filters(hevc, "") == hevc
    assert pk._video_filters([], "setts=pts=PTS") == ["-bsf:v", "setts=pts=PTS"]
    # One option for both filters: of two, ffmpeg takes the last.
    assert pk._video_filters(annex_b, "setts=pts=PTS") == [
        "-bsf:v", "hevc_mp4toannexb,setts=pts=PTS"]


def _listing(pictures: list[tuple[int, int, bool]]) -> list[str]:
    """ffprobe's lines for (presented, decoded, hidden) in ticks of 1/90000 s."""
    return [f"packet|codec_type=video|stream_index=0|pts_time={shown / 90000:.6f}|"
            f"dts_time={decoded / 90000:.6f}|flags={'_D_' if hidden else '___'}\n"
            for shown, decoded, hidden in pictures]


# 3 ticks from one picture to the next, ten of twelve hidden.
MANY = [(i * 3 - 30, i * 3 - 36, i < 10) for i in range(12)]
# A shown picture decoded among the hidden ones, and the one after the last of
# those decoded later than the first shown one is presented.
LATE = [(-3000, -4300, True), (0, -4000, False), (-300, -3700, True), (900, 500, False)]


# A hidden picture is the last one decoded before the first shown one is
# presented: none comes after it to be decoded.
LAST = [(-3000, -4300, True), (0, -4000, False), (-100, -3700, True)]


@pytest.mark.parametrize("pictures", [MANY, MANY[7:], LATE, LAST],
                         ids=["too-many", "one-too-many", "decoded-late", "hidden-last"])
def test_hidden_pictures_that_cant_be_passed_on_are_told(
    pictures: list[tuple[int, int, bool]],
) -> None:
    with pytest.raises(pk.PackageError, match="hidden before the source's start can't be packaged: "
                                              "check or replace the original, or convert it"):
        pk._squeeze(0, Fraction(1, 90000), _listing(pictures), 0.0)


def test_as_many_as_fit_are_passed_on() -> None:
    assert pk._squeeze(0, Fraction(1, 90000), _listing(MANY[8:]), 0.0).startswith("setts=")


def test_prescaled_expressions_count_in_the_copys_ticks() -> None:
    """ffmpeg 8.1 and later: every time the filter reads is then in the
    copy's time base, ten ticks to one of the source's here."""
    listed = _listing([(-600, -800, True), (-300, -700, True), (0, -600, False),
                       (300, -500, False)])
    before, after = (pk._squeeze(0, Fraction(1, 9000), listed, 0.0, prescale=prescale)
                     .replace("\\,", ",") for prescale in (False, True))
    assert before.startswith("setts=time_base=1/90000:")
    assert after.startswith("setts=prescale=1:time_base=1/90000:")
    for said in ("(STARTPTS+60)*10", "lt(PTS-STARTPTS,60)", "round((PTS-STARTPTS)/10)",
                 "(STARTDTS+20)*10", "PTS*10", "DTS*10", "duration=DURATION*10"):
        assert said in before
    for said in ("(STARTPTS+600)*1", "lt(PTS-STARTPTS,600)", "round((PTS-STARTPTS)/100)",
                 "(STARTDTS+200)*1", "PTS*1", "DTS*1", "duration=DURATION*1"):
        assert said in after


@pytest.mark.parametrize(("said", "prescales"), [
    ("  -pts  <string>\n", False), ("  -prescale  <boolean>\n", True)])
def test_whether_setts_prescales_is_asked_of_ffmpeg(
    said: str, prescales: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pk, "run_tool", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 0, said, ""))
    assert pk._setts_prescales() is prescales


@pytest.mark.parametrize(("container", "flags", "read", "taken"), [
    pytest.param("mov,mp4,m4a,3gp,3g2,mj2", "KD_", True, True, id="hidden-key"),
    pytest.param("mov,mp4,m4a,3gp,3g2,mj2", "K__", True, False, id="shown-key"),
    pytest.param("mov,mp4,m4a,3gp,3g2,mj2", "_D_", True, False, id="hidden-no-key"),
    pytest.param("matroska,webm", "KD_", False, False, id="not-an-mp4"),
])
def test_only_a_hidden_key_picture_first_in_an_mp4_is_taken(
    container: str, flags: str, read: bool, taken: bool, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = []
    said = f"pts_time=-1.000000|dts_time=-1.080000|flags={flags}\n"
    monkeypatch.setattr(pk, "run_tool", lambda cmd, **_: asked.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0, said, ""))
    given = []
    monkeypatch.setattr(pk, "_source_packets", lambda _path, _zero, read: given.append(read)
                        or "setts=pts=PTS")
    monkeypatch.setattr(pk, "_setts_prescales", lambda: True)
    probe = pk._Probe(container=container, duration_ms=7000,
                      video={"index": 0, "time_base": "1/12800"}, audio=[], subtitles=[],
                      video_index=0)

    assert bool(pk._hidden_start(tmp_path / "source", probe, 0.0)) is taken
    assert bool(asked) is read
    assert [g.keywords["prescale"] for g in given] == [True] * taken


@pytest.mark.parametrize(("own", "whole", "states"), [
    ("5.0", 7000, "5.0"), ("0.000000", 5000, "5.0"), (None, 5000, "5.0"),
    ("7.0", 5000, None), ("0.000000", 7000, None), ("0.000000", 0, None), (None, 0, None),
])
def test_a_package_is_held_to_the_length_its_file_states(
    own: str | None, whole: int, states: str | None, tmp_path: Path,
) -> None:
    """A length of 0 says nothing: the file's counts then, or none."""
    playlist = tmp_path / "v0" / "playlist.m3u8"
    playlist.parent.mkdir()
    playlist.write_text("#EXTM3U\n#EXTINF:7.0,\nseg-00001.m4s\n#EXT-X-ENDLIST\n")
    (playlist.parent / "seg-00001.m4s").write_bytes(b"x")
    probe = pk._Probe(container="mov,mp4,m4a,3gp,3g2,mj2", duration_ms=whole,
                      video={"index": 0, "duration": own}, audio=[], subtitles=[],
                      video_index=0)

    if states is None:
        pk._check_not_longer(playlist, probe, 0.0)
        return
    with pytest.raises(pk.PackageError,
                       match=rf"v0 holds 7\.0 s, the file states {states} s: check"):
        pk._check_not_longer(playlist, probe, 0.0)


def _mid_group(tmp_path: Path) -> Path:
    """An MP4 that begins inside a group of pictures: a stream copy, from CUT,
    of the clip as a transport stream, what comes before its first key picture
    kept."""
    whole = _whole(tmp_path / "whole.mp4")
    stream, out = tmp_path / "whole.ts", tmp_path / "mid.mp4"
    _ff("-i", whole, "-map", "0:v", "-map", "0:a", "-c", "copy", stream)
    _ff("-ss", CUT, "-i", stream, "-map", "0:v", "-map", "0:a", "-c", "copy", "-copyinkf", out)
    return out


@REAL
@pytest.mark.parametrize(("edits", "hidden"), [
    pytest.param(None, 2, id="2-hidden"),
    pytest.param([(7.0, 0.92)], 21, id="21-hidden"),
    pytest.param([(4.0, 0.12)], None, id="end-trimmed"),
])
def test_a_file_that_begins_with_no_key_picture_is_copied_as_ever(
    edits: list[tuple[float, float]] | None, hidden: int | None, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ffmpeg's copy leaves out what comes before the first key picture, so
    such a file needs nothing, and the filter's numbers would be wrong."""
    src = _mid_group(tmp_path)
    if edits:
        src = _edited(src, tmp_path / "edited.mp4", edits)
    flags = [f for _, _, f in _video_packets(src)]
    assert "D" in flags[0] and "K" not in flags[0], flags[0]
    assert hidden is None or sum("D" in f for f in flags) == hidden

    assert pk._hidden_start(src, pk._ffprobe(src), 0.0) == ""
    _, root = _package(tmp_path, monkeypatch, src, None)
    video, sound = (_joined(root / "hls" / name) for name in ("v0", "a0"))
    until = 4.0 if hidden is None else SECONDS
    shown = [t for t in _flashes(src) if t < until]
    assert shown, "no flash to measure by"
    assert [t for t in _flashes(video) if t < until] == pytest.approx(shown, abs=WITHIN)
    assert [t for t in _beeps(sound) if t < until] == pytest.approx(
        [t for t in _beeps(src) if t < until], abs=WITHIN)


@REAL
def test_a_cut_file_whose_picture_starts_late_counts_from_its_picture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two seconds with no picture, then the cut: the package's 0 is the first
    picture of the cut, and the captions keep their places to it."""
    late = 2.0
    src = _edited(_cut(_whole(tmp_path / "whole.mp4")), tmp_path / "late.mp4",
                  [(late, None), (SECONDS - CUT, 1.08)])
    first = _video_packets(src)[0]
    assert "D" in first[2] and 0 < first[0] < late and first[0] != first[1], first
    _, root = _package(tmp_path, monkeypatch, src, None)

    shown = [n / FPS - CUT for n in FLASHES if n / FPS >= CUT]
    assert [t for t in _flashes(_joined(root / "hls" / "v0")) if t >= BRIEF] == pytest.approx(
        shown, abs=WITHIN)
    # The list moves the picture alone: the file's captions are still where
    # the cut put them, `late` before the picture's.
    assert [start for start, _ in _cues(root / "subs" / "0.vtt")] == pytest.approx(
        [t - late for t in shown if t >= late], abs=WITHIN)


@REAL
def test_a_cut_mp4_with_uneven_picture_times_gives_each_picture_its_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One picture left out just before the group the cut falls into, which
    puts a gap of two first among its decode times, and one held before the
    last two, so that the playlist's durations are written again
    (fragments.py): the last picture still lasts one picture's length, not a
    tick."""
    uneven = tmp_path / "uneven.mp4"
    _ff("-i", _whole(tmp_path / "whole.mp4"), "-map", "0", "-vf",
        "select='not(eq(n\\,98))*(lt(t\\,10.6)+gte(t\\,11.92))'", "-fps_mode", "vfr",
        "-enc_time_base", "1/12800", "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2",
        "-g", "250", "-sc_threshold", "0", "-force_key_frames", "expr:gte(t,n_forced*2)",
        "-pix_fmt", "yuv420p", "-c:a", "copy", "-c:s", "copy", uneven)
    src = _shaped(_cut(uneven))
    decoded = [at for _, at, _ in _video_packets(src)]
    assert decoded[1] - decoded[0] > 1.5 * (decoded[2] - decoded[1])
    _, root = _package(tmp_path, monkeypatch, src, None)

    assert _holds_its_places(root, CUT) == ["v0"]
    before = sum("D" in flags for _, _, flags in _video_packets(src))
    times = sorted(t for t, _, _ in _video_packets(_joined(root / "hls" / "v0")))
    assert len(set(times)) == len(times) == len(_video_packets(src))
    assert times[before] < BRIEF
    # The playlist ends where the last picture does, one picture after it.
    assert sum(_extinf(root / "hls" / "v0" / "playlist.m3u8")) == pytest.approx(
        times[-1] + 1 / FPS, abs=WITHIN)


@REAL
def test_a_copy_longer_than_its_source_is_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filter that counts the copy's times otherwise than meant: every tool
    ends well, and the package is eight times the file."""
    src = _whole(tmp_path / "whole.mp4")
    monkeypatch.setattr(pk, "_hidden_start",
                        lambda *_: "setts=pts=PTS*8:dts=DTS*8:duration=DURATION*8")
    with pytest.raises(pk.PackageError, match=r"longer than its source: v0 holds 9\d\.\d s, "
                                              r"the file states 12\.0 s: check or replace"):
        _package(tmp_path, monkeypatch, src, None)
    assert not list((tmp_path / "packages").rglob(".complete"))


def _edited(src: Path, out: Path, edits: list[tuple[float, float | None]]) -> Path:
    """`src` (its moov last, as ffmpeg writes it) with these edits for its
    picture: (seconds shown, from seconds into its media; None for a time with
    no picture)."""
    data = src.read_bytes()

    def boxes(start: int, end: int):
        while start + 8 <= end:
            size, kind = struct.unpack_from(">I4s", data, start)
            yield kind, start, start + size
            start += size

    def inside(span: tuple[int, int], name: bytes) -> list[tuple[int, int]]:
        return [(a, b) for kind, a, b in boxes(span[0] + 8, span[1]) if kind == name]

    [moov] = [(a, b) for kind, a, b in boxes(0, len(data)) if kind == b"moov"]
    assert moov[1] == len(data), "moov is not the last box"
    video = next(t for t in inside(moov, b"trak")
                 if b"vide" in data[t[0]:t[1]])
    [mdia] = inside(video, b"mdia")
    [mdhd] = inside(mdia, b"mdhd")
    scale = struct.unpack_from(">I", data, mdhd[0] + 20)[0]
    [mvhd] = inside(moov, b"mvhd")
    movie = struct.unpack_from(">I", data, mvhd[0] + 20)[0]
    [edts] = inside(video, b"edts")
    rows = b"".join(struct.pack(">Ii", round(shown * movie),
                                -1 if media is None else round(media * scale))
                    + b"\x00\x01\x00\x00" for shown, media in edits)
    elst = struct.pack(">I4sII", 16 + len(rows), b"elst", 0, len(edits)) + rows
    new = struct.pack(">I4s", 8 + len(elst), b"edts") + elst
    made = bytearray(data[:edts[0]] + new + data[edts[1]:])
    grown = len(new) - (edts[1] - edts[0])
    for at in (moov[0], video[0]):
        struct.pack_into(">I", made, at, struct.unpack_from(">I", made, at)[0] + grown)
    out.write_bytes(made)
    return out


@REAL
@pytest.mark.parametrize("edits", [[(3.0, 1.08)], [(2.0, 1.08), (2.0, 5.08)]],
                         ids=["end-cut-off", "middle-cut-out"])
def test_a_package_that_would_show_what_the_file_hides_is_not_made(
    edits: list[tuple[float, float]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _edited(_cut(_whole(tmp_path / "whole.mp4")), tmp_path / "edited.mp4", edits)
    with pytest.raises(pk.PackageError, match="leaves out pictures at its end or in its middle.*"
                                              "check or replace the original, or convert it"):
        _package(tmp_path, monkeypatch, src, None)
    assert not list((tmp_path / "packages").rglob(".complete"))


def test_shakas_refusal_of_a_start_is_told(monkeypatch: pytest.MonkeyPatch,
                                           tmp_path: Path) -> None:
    said = "mp4_muxer.cc:1] Unsupported negative pts when there is an offset between pts and dts."
    monkeypatch.setattr(pk, "run_tool", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 2, "", said))
    with pytest.raises(pk.PackageError, match="begins before the film's start.*"
                                              "check or replace the original"):
        pk._run_shaka(["packager"], tmp_path, "media")
