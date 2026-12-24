"""The numbers a package says of itself, each found a second way, with real
ffmpeg and shaka-packager (skipped where they are not on PATH).

Every clip shows a white frame and sounds a beep at the same instants. The
package is decoded, as a player that honours its edit lists has it: when its
pictures start is when a flash is shown, less how far the flash lies behind the
original's first picture; when a sound starts is when its beep is heard, less
how many samples of the original's sound come before it. Neither knows of a
box, an edit list or an encoder's priming, which the numbers are read from. The
pictures are those a decoder gives, and a subtitle's lines are those ffprobe
finds in its file.

The gate of the schemas repository is then asked of a finished version, by a
true scan of its original: it names nothing of a right package, and the number
that is off of one whose sound was moved, whose pictures were taken out or whose
subtitle lost a line, in its files."""

from __future__ import annotations

import array
import hashlib
import json
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from test_library_real import ITEM, SOURCE, VERSION, Catalog, _record, _validate
from test_measured import box, full
from test_origin_real import _pgs_display

from packager import finished_numbers, measured, worker
from packager import libv2_records as rec
from packager import packager as pk
from packager.katalog import ClaimedItem
from packager.renditions import resolve_inputs


def _encoders() -> str:
    if shutil.which("ffmpeg") is None:
        return ""
    return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


pytestmark = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager"))
    or not all(e in _encoders() for e in ("libx264", "libx265", "libopus")),
    reason="needs ffmpeg/ffprobe with libx264, libx265 and libopus, and shaka-packager on PATH")

SECONDS = 8
AT = 2.0                 # the first flash and the first beep, and one every 2 s from there
WITHIN_MS = 1.6          # the number's own rounding, and where a beep is heard to begin
HE_AAC = Path(__file__).parent / "fixtures" / "beeps-he-aac.m4a"


def _ff(*args: object) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    *map(str, args)], check=True, stdin=subprocess.DEVNULL)


def _out(*args: object) -> str:
    return subprocess.run([*map(str, args)], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout


def _picture(rate: str, size: str = "320x180", tail: str = "") -> str:
    """White for the frames of 60 ms from each instant on."""
    return (f"color=c=gray:s={size}:r={rate}:d={SECONDS},format=yuv420p,"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:"
            f"enable='gte(t,{AT}-0.001)*lt(mod(t+0.001,{AT}),0.06)'{tail}")


def _beep(channels: int = 2, late: float = 0.0, loud: float = 0.5) -> str:
    """40 ms of 1 kHz from each instant on, of a sound that begins `late`."""
    n = f"(n+{round(late * 48000)})"
    on = f"gte({n}\\,{round(AT * 48000)})*lt(mod({n}\\,{round(AT * 48000)})\\,1920)"
    one = f"{loud}*sin(2*PI*1000*{n}/48000)*{on}"
    layout = {2: "stereo", 6: "5.1"}[channels]
    return (f"aevalsrc=exprs='{'|'.join([one] * channels)}':c={layout}:s=48000:"
            f"d={SECONDS - late}")


X264 = ("-c:v", "libx264", "-preset", "ultrafast", "-g", "48", "-keyint_min", "48",
        "-sc_threshold", "0")
X265 = ("-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1", "-x265-params",
        "keyint=48:min-keyint=48:scenecut=0:bframes=2:log-level=error")
B2, B0 = ("-bf", "2"), ("-bf", "0")


def _clip(path: Path, rate: str, picture: tuple[str, ...], sounds: list[tuple[str, ...]], *,
          channels: int = 2, late: float = 0.0, loud: float = 0.5, tail: str = "") -> Path:
    """The clip: its picture, and a sound for each of `sounds`, their codecs."""
    args: list[object] = ["-f", "lavfi", "-i", _picture(rate, tail=tail)]
    for _ in sounds:
        args += [*(["-itsoffset", late] if late else []), "-f", "lavfi", "-i",
                 _beep(channels, late, loud)]
    args += ["-map", "0:v", *picture, *(["-fps_mode", "passthrough"] if tail else [])]
    for i, codec in enumerate(sounds):
        args += ["-map", f"{i + 1}:a", f"-c:a:{i}", *codec]
    _ff(*args, path)
    return path


# ---------------------------------------------------------------- the second way

def _frames(path: Path) -> list[tuple[float, float]]:
    """(when it is presented, how bright it is) of every picture a decoder
    gives, those the edit list puts before 0 left out."""
    out = _out("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-copyts", "-i", path,
               "-map", "0:v:0", "-vf",
               "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
               "-fps_mode", "passthrough", "-f", "null", "-")
    at = [float(x) for x in re.findall(r"pts_time:([-\d.]+)", out)]
    light = [float(x) for x in re.findall(r"YAVG=([\d.]+)", out)]
    return [(t, y) for t, y in zip(at, light, strict=True) if t > -0.001]


def _flash(frames: list[tuple[float, float]]) -> float:
    return next(t for t, y in frames if y > 180)


def _heard(path: Path, stream: int = 0) -> tuple[float, float]:
    """(when the first sample a decoder gives is presented, seconds; how long
    after it the first beep begins)."""
    first = _out("ffprobe", "-v", "error", "-select_streams", f"a:{stream}", "-show_entries",
                 "frame=pts_time", "-read_intervals", "%+#4", "-of", "csv=p=0", path)
    pcm = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-map", f"0:a:{stream}",
         "-af", "pan=mono|c0=c0", "-ar", "48000", "-f", "f32le", "-"],
        capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
    samples = array.array("f", pcm)
    loud = 0.12 * max(samples)
    return (float(first.split()[0].strip(",")),
            next(i for i, x in enumerate(samples) if abs(x) > loud) / 48000)


def _joined(rendition: Path, tmp: Path) -> Path:
    out = tmp / f"{rendition.name}.mp4"
    out.write_bytes(b"".join(p.read_bytes() for p in [
        rendition / "init.mp4", *sorted(rendition.glob("seg-*.m4s"))]))
    return out


def _confirm(root: Path, package: dict, original: Path, tmp: Path, *, whole: bool = True) -> None:
    """Every number of the package's renditions against what a decoder has of
    them and of the original."""
    tmp.mkdir()
    had = _frames(original)
    for v in package["renditions"]["video"]:
        frames = _frames(_joined(root / v["dir"], tmp))
        assert v["pictures"] == len(frames), v["dir"]
        if whole:
            assert v["pictures"] == len(had), v["dir"]
        start = _flash(frames) - (_flash(had) - had[0][0])
        assert v["startMs"] == pytest.approx(start * 1000, abs=WITHIN_MS), v["dir"]
    sounds = [*package["renditions"]["audio"], *package["renditions"]["audioSurround"]]
    for a in sounds:
        first, before = _heard(_joined(root / a["dir"], tmp))
        # What of the original's sound lies before the package's clock begins
        # is hidden: the sound starts with it then.
        start = max(first + before - _heard(original, a["idx"])[1], 0.0)
        assert a["startMs"] == pytest.approx(start * 1000, abs=WITHIN_MS), a["dir"]


def _inbox(d: Path, src: Path, *rungs: tuple[str, tuple[str, ...]], more: dict | None = None,
           encoder: str = "libx265") -> Path:
    """A transcoder's handoff on the shared timeline: the original's own
    stream (no `rungs`), or an encode for each, the first with the original's
    sounds and subtitles in it."""
    inbox = d / "inbox" / ITEM
    inbox.mkdir(parents=True)
    offset = -float(_out("ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of",
                         "csv=p=0", src).strip() or 0)
    video = [{"id": "v0", "label": "source", "file": None, "mode": "copy"}]
    if rungs:
        video = []
    for i, (scale, codec) in enumerate(rungs):
        _ff("-i", src, *(["-map", "0"] if i == 0 else ["-map", "0:v"]), "-c", "copy", *codec,
            "-vf", f"scale={scale}", "-enc_time_base:v", "demux", "-fps_mode", "passthrough",
            "-f", "matroska", inbox / f"v{i}.mkv")
        video.append({"id": f"v{i}", "label": scale.split(":")[1] + "p", "file": f"v{i}.mkv",
                      "mode": "encode", "encoder": encoder})
    (inbox / "renditions.json").write_text(json.dumps({
        "version": 1, "itemId": ITEM, "segmentSeconds": 4, "keyframes": "source",
        "timestampOffset": offset, "video": video, **(more or {})}))
    return inbox


def _package(tmp: Path, monkeypatch, src: Path, inbox: Path | None = None,
             **options) -> tuple[dict, Path]:
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp / "packages")
    (tmp / "packages").mkdir()
    manifest = pk.package_item(
        ITEM, str(src), "movie", title="clip", trickplay=False,
        inputs=resolve_inputs(inbox, str(src)) if inbox else None,
        options=pk.PackageOptions(**{"stereo_loudness": None, **options}))
    return manifest, tmp / "packages" / "movies" / ITEM[:2] / ITEM


# ---------------------------------------------------------------- the cases

AAC, AC3, EAC3 = ("aac",), ("ac3",), ("eac3",)
OPUS, FLAC = ("libopus",), ("flac",)
UNEVEN = ",setpts='PTS+if(gte(N\\,60)\\,0.4/TB\\,0)+mod(N\\,3)*0.004/TB'"


@pytest.mark.parametrize("contract", [False, True], ids=["as-is", "contract"])
@pytest.mark.parametrize(("name", "rate", "picture", "sounds", "how"), [
    pytest.param("c.mp4", "25", (*X264, *B2), [AAC], {}, id="mp4-aac-25"),
    pytest.param("c.mp4", "50", (*X264, *B0), [AC3], {"channels": 6}, id="mp4-ac3-50"),
    pytest.param("c.mkv", "24000/1001", (*X264, *B2), [AAC, AC3], {}, id="mkv-aac-ac3-23.976"),
    pytest.param("c.mkv", "30000/1001", X265, [EAC3], {"channels": 6}, id="mkv-eac3-copied-29.97"),
    pytest.param("c.mkv", "25", (*X264, *B2), [EAC3], {"channels": 6, "late": 0.7},
                 id="mkv-eac3-copied-late"),
    pytest.param("c.mkv", "25", (*X264, *B2), [FLAC], {"channels": 6, "late": 0.7},
                 id="mkv-flac-encoded-late"),
    pytest.param("c.mkv", "50", (*X264, *B2), [OPUS], {}, id="mkv-opus-50"),
    pytest.param("c.mp4", "25", (*X264, *B2), [AAC], {"late": 0.5}, id="mp4-aac-late"),
    pytest.param("c.mkv", "25", (*X264, *B2), [], {}, id="no-sound"),
    pytest.param("c.mkv", "25", (*X264, *B0), [AAC], {"tail": UNEVEN}, id="variable-rate"),
    pytest.param("c.mkv", "25", (*X264, *B2, "-x264-params", "open-gop=1"), [AAC], {},
                 id="open-groups"),
])
def test_a_copied_picture_and_its_sounds(tmp_path: Path, monkeypatch, contract: bool, name: str,
                                         rate: str, picture, sounds, how: dict) -> None:
    src = _clip(tmp_path / name, rate, picture, sounds, **how)
    inbox = _inbox(tmp_path, src) if contract else None
    manifest, root = _package(tmp_path, monkeypatch, src, inbox)
    ren = manifest["renditions"]
    assert len(ren["audio"]) == len(sounds)
    assert len(ren["audioSurround"]) == (how.get("channels") == 6)
    if ren["audioSurround"]:
        assert ren["audioSurround"][0]["mode"] == ("copy" if sounds == [EAC3] else "encode")
    _confirm(root, manifest, src, tmp_path / "joined")
    if late := how.get("late"):
        apart = ren["audio"][0]["startMs"] - ren["video"][0]["startMs"]
        assert apart == pytest.approx(late * 1000, abs=25)       # the original's own priming apart


def test_an_encoded_picture_in_several_qualities(tmp_path: Path, monkeypatch) -> None:
    src = _clip(tmp_path / "c.mkv", "24000/1001", (*X264, *B2), [AC3, AAC], channels=6)
    inbox = _inbox(tmp_path, src, ("320:180", X265), ("160:90", X265))
    manifest, root = _package(tmp_path, monkeypatch, src, inbox)
    videos = manifest["renditions"]["video"]
    assert [(v["id"], v["encoder"]) for v in videos] == [("v0", "libx265"), ("v1", "libx265")]
    assert videos[0]["pictures"] == videos[1]["pictures"] == 192
    _confirm(root, manifest, src, tmp_path / "joined")
    for r in [*videos, *manifest["renditions"]["audio"]]:
        assert r["durationMs"] == pytest.approx(SECONDS * 1000, abs=50)


def test_a_sound_of_he_aac(tmp_path: Path, monkeypatch) -> None:
    # Its packets are twice as long as AAC-LC's; the stereo made from it is ffmpeg's AAC-LC.
    picture = _clip(tmp_path / "p.mkv", "25", (*X264, *B2), [])
    src = tmp_path / "c.mp4"
    _ff("-i", picture, "-i", HE_AAC, "-map", "0:v", "-map", "1:a", "-c", "copy", src)
    assert _out("ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                "stream=profile", "-of", "csv=p=0", src).startswith("HE-AAC")
    manifest, root = _package(tmp_path, monkeypatch, src)
    _confirm(root, manifest, src, tmp_path / "joined")


def test_a_quiet_sound_that_was_lifted(tmp_path: Path, monkeypatch) -> None:
    # Its rendition is made a second time, into a file of its own.
    src = _clip(tmp_path / "c.mkv", "25", (*X264, *B2), [AAC], late=0.7, loud=0.05)
    lifted = []
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(
        256 * 10**9, 56 * 10**9, 200 * 10**9))
    real = pk._stereo_loudness_of
    monkeypatch.setattr(pk, "_stereo_loudness_of",
                        lambda *a: lifted.append(real(*a)) or lifted[-1])
    manifest, root = _package(tmp_path, monkeypatch, src, stereo_loudness=-20.0)
    assert lifted[0].lifted == 1
    _confirm(root, manifest, src, tmp_path / "joined")


def _cut(whole: Path, at: float) -> Path:
    out = whole.with_name(f"cut-{whole.name}")
    _ff("-ss", at, "-i", whole, "-map", "0", "-c", "copy", out)
    return out


def test_a_cut_mp4(tmp_path: Path, monkeypatch) -> None:
    # The pictures from the key picture at 0 to the cut at 0.6 s are hidden by its edit list.
    src = _cut(_clip(tmp_path / "c.mp4", "25", (*X264, *B0), [AAC]), 0.6)
    assert len(_frames(src)) == 185
    manifest, root = _package(tmp_path, monkeypatch, src)
    [v] = manifest["renditions"]["video"]
    held = len(measured._held(root / v["dir"], Path.read_bytes).samples)
    assert held == 200, "its package holds the hidden ones too"
    frames = _frames(_joined(root / v["dir"], tmp_path))
    assert v["startMs"] == pytest.approx((_flash(frames) - 1.4) * 1000, abs=WITHIN_MS)
    assert v["pictures"] == 185 == len(frames)
    [a] = manifest["renditions"]["audio"]
    first, before = _heard(_joined(root / a["dir"], tmp_path))
    assert a["startMs"] == pytest.approx((first + before - 1.4) * 1000, abs=WITHIN_MS)


def test_a_file_that_begins_within_an_open_group(tmp_path: Path, monkeypatch) -> None:
    # Cut at a key picture whose group is open: the pictures shown before it were made from
    # ones that are gone. How many a player shows isn't told by the file, so no number is.
    whole = _clip(tmp_path / "c.mkv", "25", (*X264, "-bf", "2", "-b_strategy", "0",
                                             "-x264-params", "open-gop=1"), [AAC])
    src = tmp_path / "from.mkv"
    flags = _out("ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                 "packet=flags", "-of", "csv=p=0", whole).split()
    second = [n for n, f in enumerate(flags) if "K" in f][1]
    _ff("-i", whole, "-map", "0:v", "-c", "copy", "-bsf:v", f"noise=drop=lt(n\\,{second})", src)
    packets = [tuple(map(float, x.split(",")[:2])) for x in _out(
        "ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time,size",
        "-of", "csv=p=0", src).split()]
    assert min(packets)[0] < packets[0][0], "no picture is shown before the first key picture"
    manifest, _root = _package(tmp_path, monkeypatch, src)
    [v] = manifest["renditions"]["video"]
    assert "startMs" not in v and "pictures" not in v and v["durationMs"] > 0


# ---------------------------------------------------------------- subtitles

LINES = [(1.0, "One"), (2.0, "<i>Two</i>"), (3.0, "\u00a0"), (4.0, "Four\nand more"),
         (5.0, "{\\an8}"), (6.0, "Six")]


def _srt(path: Path, lines: list[tuple[float, str]]) -> Path:
    path.write_text("".join(f"{n}\n00:00:0{t:.3f} --> 00:00:0{t + 0.8:.3f}\n{text}\n\n".replace(
        ".", ",") for n, (t, text) in enumerate(lines, 1)))
    return path


def _ass(path: Path, texts: list[str]) -> Path:
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 180\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize\nStyle: Default,Arial,20\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,no line\n"
        + "".join(f"Dialogue: 0,0:00:0{n}.00,0:00:0{n}.80,Default,,0,0,0,,{text}\n"
                  for n, text in enumerate(texts, 1)))
    return path


def _packets(path: Path) -> int:
    """How many lines ffprobe finds in a subtitle's file. A PGS file's segments
    are a packet each there, until ffmpeg puts them together for Matroska."""
    if path.suffix == ".sup":
        _ff("-i", path, "-map", "0", "-c", "copy", path := path.with_suffix(".mkv"))
    return int(re.findall(r"\d+", _out(
        "ffprobe", "-v", "error", "-count_packets", "-select_streams", "s:0", "-show_entries",
        "stream=nb_read_packets", "-of", "csv=p=0", path))[0])


def _texts(path: Path) -> list[str]:
    """What each line of a subtitle's file shows, as ffmpeg writes it as plain
    text."""
    out = _out("ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-c:s", "text", "-f", "srt",
               "-").replace("\r", "")
    return [re.sub(r"<[^>]*>|\{[^}]*\}", "", b.partition("\n")[2].partition("\n")[2]).strip()
            for b in re.split(r"\n\n(?=\d+\n)", out.strip() + "\n") if b.strip()]


def test_the_lines_of_every_subtitle(tmp_path: Path, monkeypatch) -> None:
    pgs = tmp_path / "s.sup"
    pgs.write_bytes(b"".join(_pgs_display(t, True) + _pgs_display(t + 0.5, False)
                             for t in (1.0, 3.0, 5.0)))
    texts = ["{\\i1}One{\\i0}", "Two\\Nlines", "{\\an8}", "{\\i1}{\\i0}", "{\\p1}m 0 0 l 9 9{\\p0}"]
    vob = "dvdsub" in _encoders() and shutil.which("mkvextract") is not None
    src = tmp_path / "c.mkv"
    _ff("-f", "lavfi", "-i", _picture("25"), "-i", _srt(tmp_path / "s.srt", LINES),
        "-i", _ass(tmp_path / "s.ass", texts), "-i", pgs, "-map", "0:v", "-map", "1", "-map", "2",
        "-map", "3", *(["-map", "3"] if vob else []), *X264, "-c:s:0", "srt", "-c:s:1", "copy",
        "-c:s:2", "copy", *(["-c:s:3", "dvdsub"] if vob else []), src)
    beside = {"id": "a1", "path": str(_srt(tmp_path / "c.de.srt", LINES[:4])), "language": "ger"}
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "packages")
    (tmp_path / "packages").mkdir()
    manifest = pk.package_item(ITEM, str(src), "movie", title="clip", trickplay=False,
                               subtitle_files=[beside], options=pk.PackageOptions())
    root = tmp_path / "packages" / "movies" / ITEM[:2] / ITEM
    subs = {s["id"]: s for s in manifest["subtitles"]}
    assert [s["format"] for s in subs.values()] == [
        "webvtt", "webvtt", "pgs", *(["vobsub"] if vob else []), "webvtt"]
    for s in subs.values():
        for entry in (s, s.get("styled")):
            if entry:
                assert entry["cues"] == _packets(root / entry["path"]), entry
    said = [(s["cues"], s.get("emptyCues")) for s in subs.values()]
    # A drawing is something, in the script and as the text ffmpeg makes of its commands.
    # Of three pictures PGS clears each with a set of its own, and VobSub's know their end.
    assert said == [(6, 2), (5, 2), (6, None), *([(3, None)] if vob else []), (4, 1)]
    assert subs["sub1"]["styled"] == {"path": "subs/1.ass", "format": "ass", "cues": 5,
                                      "emptyCues": 2}
    for n in ("sub0", "sub1"):
        # Those that show something: ffmpeg leaves some of the others out.
        shows = [t for t in _texts(root / subs[n]["path"]) if t]
        assert len(shows) == subs[n]["cues"] - subs[n]["emptyCues"], shows


# ---------------------------------------------------------------- a finished version, the gate

def _scan(src: Path) -> dict:
    """What a transcoder that read the whole original says of its fields."""
    v = next(s for s in json.loads(_out(
        "ffprobe", "-v", "error", "-count_packets", "-show_streams", "-of", "json", src))["streams"]
        if s["codec_type"] == "video")
    n = int(v["nb_read_packets"])
    return {
        "found": "progressive", "done": "none", "judgedBy": "pictures",
        "fieldOrder": "progressive", "order": None, "orderBy": None, "orderSeen": False,
        "frameRate": v["avg_frame_rate"], "filter": None,
        "idet": {"frames": n, "tff": 0, "bff": 0, "progressive": n, "undetermined": 0,
                 "repeatedTop": 0, "repeatedBottom": 0, "matchedCombed": 0,
                 "windows": {"film": 0, "video": 0, "whole": 1, "unsure": 0, "detail": 0}},
        "verified": {
            "form": 1, "streamIndex": v["index"], "codec": v["codec_name"], "ok": True,
            "complete": True, "why": None, "sampleDone": "none", "sampleFound": "progressive",
            "frames": n, "packets": n, "leading": 0, "determined": n, "interlacedFrames": 0,
            "chunksInFields": 0, "otherOrder": 0, "matchedUnsure": 0, "seen": 0, "blindRun": 0,
            "combedOut": 0, "combedOutRun": 0, "repeats": 0, "offCadence": 0,
            "droppedDistinct": 0, "uncertainCycles": 0, "sizeBytes": src.stat().st_size,
            "qh1": rec.qh1(str(src)),
            "sha256": "sha256:" + hashlib.sha256(src.read_bytes()).hexdigest()}}


@pytest.fixture(scope="module")
def finished(tmp_path_factory) -> tuple[Path, Path, Path, dict]:
    """A version of an original that went through the worker, its picture
    encoded: (library, version folder, original, the read a deletion carries)."""
    tmp = tmp_path_factory.mktemp("finished")
    lib, work = tmp / "library", tmp / "work"
    arrival = work / "incoming" / "Clip (2024)"
    arrival.mkdir(parents=True)
    src = arrival / "Clip (2024).mkv"
    clip = _clip(tmp / "p.mkv", "25", (*X264, *B2), [AAC, AC3], channels=6)
    texts = [f"Line {n}" for n in range(1, 8)]
    _ff("-i", clip, "-i", _srt(tmp / "s.srt", [(float(n), t) for n, t in enumerate(texts, 1)]),
        "-i", _ass(tmp / "s.ass", texts), "-map", "0", "-map", "1", "-map", "2", "-c", "copy",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ger",
        "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=ger", src)
    (arrival / "Clip (2024).de.srt").write_text("1\n00:00:05,000 --> 00:00:06,000\nHallo.\n")
    _inbox(work, src, ("320:180", X265), more={"scan": _scan(src)})
    record = _record(lib, work, src)
    record["durationMs"] = SECONDS * 1000
    record["library"]["build"]["segments"] = []
    catalog = Catalog()
    catalog.get_steps = lambda _id: {"transcode": "done"}  # type: ignore[method-assign]
    probe = json.loads(_out("ffprobe", *rec.FFPROBE_ARGS, src))
    [read] = [dict(w, scan=rec.caption_scan(str(src), probe)[i])
              for i, w in rec.caption_windows(str(src), probe).items()]
    assert read["scan"]["complete"] is True
    kept = tmp / "original.mkv"
    shutil.copyfile(src, kept)
    worker._process_one(ClaimedItem.from_json(record), catalog,  # type: ignore[arg-type]
                        pk.PackageOptions(surround_codec="eac3", stereo_loudness=None,
                                          preferred_languages=("en",)))
    assert [s for s, _ in catalog.written] == ["in_progress", "done"], catalog.written
    return lib, Path(record["library"]["build"]["versionDir"]), kept, read


def _gate(vdir: Path, read: dict) -> dict[str, str | None]:
    """What the gate names of deleting the version's original."""
    source = vdir.parent.parent / "sources" / SOURCE
    package = json.loads((vdir / "package.json").read_text())
    standing = rec.package_standing(
        package, (vdir / ".complete").read_text(), rec.sha_file(str(vdir / "package.json")),
        rec.sha_file(str(vdir / "checksums.sha256")))
    return rec.version_gate(
        json.loads((vdir / "version.json").read_text()),
        [json.loads((source / "source.json").read_text())], package, standing, [package],
        [json.loads((source / "ffprobe.json").read_text())], [[read]])


NAMED = ("soundStart", "pictures", "subtitleCues", "duration", "sources", "records", "package",
         "copiedPicture", "interlaced", "closedCaptions")


def test_the_gate_names_nothing_of_a_right_package(finished) -> None:
    _lib, vdir, _original, read = finished
    assert _gate(vdir, read) == {}


def test_a_finished_version_says_the_numbers_and_validates(finished, tmp_path: Path) -> None:
    lib, vdir, original, _read = finished
    package = json.loads((vdir / "package.json").read_text())
    assert package["sourceIds"] == [SOURCE]
    assert package["scan"]["verified"]["ok"] is True
    for kind in ("audio", "audioSurround"):
        for a in package["renditions"][kind]:
            a["idx"] = a["sourceStreamIndex"] - 1
    _confirm(vdir, package, original, tmp_path / "joined")
    assert [(s["cues"], s["emptyCues"]) for s in package["subtitles"]] == [(7, 0), (7, 0), (1, 0)]
    copied = tmp_path / "library"
    shutil.copytree(lib, copied)
    from test_library_real import _catalogs_part
    _catalogs_part(copied / "movies" / ITEM[:2] / ITEM)
    _validate(copied)


# ---------------------------------------------------------------- a package that lost something

def _again(folder: Path) -> None:
    """Close the chain of a version whose files were changed, its record
    without its numbers, as a package from before them has it."""
    package = json.loads((folder / "package.json").read_text())
    for kind in package["renditions"].values():
        for r in kind:
            r.pop("startMs", None)
            r.pop("pictures", None)
    for s in package["subtitles"]:
        for entry in (s, s.get("styled") or {}):
            entry.pop("cues", None)
            entry.pop("emptyCues", None)
    listed = [rec.record_entry("version.json", (folder / "version.json").read_bytes()),
              *rec.package_files(str(folder), rec.PACKAGE_DIRS)]
    sums, package["checksums"] = rec.checksums(listed)
    (folder / "checksums.sha256").write_bytes(sums)
    body = rec.json_bytes(package)
    (folder / "package.json").write_bytes(body)
    (folder / ".complete").write_bytes(rec.complete(body))


def _later(rendition: Path, ticks: int) -> None:
    """Move a rendition's samples `ticks` later, in every segment."""
    for seg in rendition.glob("seg-*.m4s"):
        data = bytearray(seg.read_bytes())
        at = data.index(b"tfdt") + 4
        form = ">Q" if data[at] == 1 else ">I"
        struct.pack_into(form, data, at + 4, struct.unpack_from(form, data, at + 4)[0] + ticks)
        seg.write_bytes(data)


def _shorter(rendition: Path, drop: int) -> None:
    """Take the last `drop` pictures out of a rendition's last segment."""
    seg = sorted(rendition.glob("seg-*.m4s"))[-1]
    track = measured._track((rendition / "init.mp4").read_bytes())
    data = seg.read_bytes()
    boxes = {k: (a, b) for k, a, b in measured._boxes(data)}
    a, b = boxes[b"moof"]
    base, samples, _, _ = measured._traf(data[a - 8:b], track)
    samples = samples[:-drop]
    rows = b"".join(struct.pack(">IIi", d, n, o) for d, o, n in samples)

    def moof(at: int) -> bytes:
        return box(b"moof", full(b"mfhd", 0, struct.pack(">I", 1)), box(
            b"traf", full(b"tfhd", 0x020000, struct.pack(">I", track.id)),
            full(b"tfdt", 0, struct.pack(">Q", base), version=1),
            full(b"trun", 0xB01, struct.pack(">Ii", len(samples), at), rows, version=1)))

    media = boxes[b"mdat"][0]
    seg.write_bytes(moof(len(moof(0)) + 8) + box(
        b"mdat", data[media:media + sum(n for _, _, n in samples)]))


def _without_a_line(path: Path) -> None:
    text = path.read_text()
    path.write_text(text.replace("Dialogue: 0,0:00:03.00", "Comment: 0,0:00:03.00")
                    if path.suffix == ".ass"
                    else re.sub(r"00:03\.000 --> .*\n.*\n\n?", "", text, count=1))


@pytest.mark.skipif(not hasattr(pk, "_hidden_start"),
                    reason="this packager refuses to copy a cut MP4's B pictures")
@pytest.mark.parametrize("picture", [
    pytest.param(("-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "100",
                  "-keyint_min", "100", "-sc_threshold", "0"), id="h264"),
    pytest.param(("-c:v", "libx264", "-preset", "veryfast", "-bf", "8", "-b_strategy", "0", "-g",
                  "100", "-keyint_min", "100", "-sc_threshold", "0"), id="deep-reordering"),
    pytest.param(("-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1", "-x265-params",
                  "keyint=100:min-keyint=100:scenecut=0:bframes=3:log-level=error"), id="hevc"),
])
def test_pictures_from_before_a_cut_stand_in_for_none(tmp_path: Path, monkeypatch, picture) -> None:
    # Cut in a group of B pictures: no edit list of the package hides the 60 from before it.
    src = _cut(_clip(tmp_path / "c.mp4", "25", picture, [AAC]), 2.4)
    flags = _out("ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                 "packet=flags", "-of", "csv=p=0", src).split()
    before, had = sum("D" in f for f in flags), _frames(src)
    assert before == 60 and len(had) == len(flags) - before == 140
    manifest, root = _package(tmp_path, monkeypatch, src)
    [v] = manifest["renditions"]["video"]
    frames = _frames(_joined(root / v["dir"], tmp_path))
    assert len(frames) == 200, "a decoder gives those from before the cut too"
    assert v["pictures"] == len(had) == sum(t > frames[0][0] + 0.02 for t, _ in frames) + 1
    start = _flash([f for f in frames if f[0] > 0.1]) - (_flash(had) - had[0][0])
    assert v["startMs"] == pytest.approx(start * 1000, abs=WITHIN_MS)

    # The gate, of a read-through that counted the 140 the original shows.
    probe = json.loads(_out("ffprobe", *rec.FFPROBE_ARGS, src))
    scan = _scan(src)
    scan["verified"]["leading"] = before
    monkeypatch.setattr(rec, "frames_proven", lambda *_: True)

    def lost() -> str | None:
        return rec.pictures_lost([{"container": {"durationMs": 5600}}], [probe], manifest,
                                 [{"scan": scan}])

    assert lost() is None
    _shorter(root / v["dir"], 10)
    v.update(measured.picture(root / v["dir"]))
    assert v["pictures"] == 130
    assert lost() == "its top video rendition has 130 pictures, the original 140"


@pytest.mark.parametrize(("change", "named"), [
    pytest.param(lambda v: None, [], id="nothing"),
    pytest.param(lambda v: _later(v / "hls/a0", 2880), ["soundStart"], id="stereo-60-ms-later"),
    pytest.param(lambda v: _later(v / "hls/a2", 2880), ["soundStart"], id="surround-60-ms-later"),
    pytest.param(lambda v: _shorter(v / "hls/v0", 3), ["pictures"], id="3-pictures-gone"),
    pytest.param(lambda v: _without_a_line(v / "subs/0.vtt"), ["subtitleCues:3"],
                 id="a-line-gone"),
    pytest.param(lambda v: _without_a_line(v / "subs/1.ass"), ["subtitleCues:4"],
                 id="a-line-of-the-script-gone"),
])
def test_the_gate_names_what_a_finished_package_lacks(
    finished, tmp_path: Path, capsys, change, named: list[str],
) -> None:
    # The numbers are given to it afterwards, from its files as they are now.
    lib, vdir, _original, read = finished
    copied = tmp_path / "library"
    shutil.copytree(lib, copied)
    folder = copied / vdir.relative_to(lib)
    change(folder)
    _again(folder)
    kept = _gate(folder, read)
    assert {"soundStart", "pictures", "subtitleCues:3", "subtitleCues:4"} <= set(kept), kept
    assert finished_numbers.main([str(copied), "--apply"]) == 0, capsys.readouterr().out
    assert sorted(_gate(folder, read)) == named
    assert rec.chain_problems(str(folder), full=True) == []
    if not named:
        # Byte for byte what the packager says of a new one, but for the order of its keys.
        assert json.loads((folder / "package.json").read_text()) == json.loads(
            (vdir / "package.json").read_text())
    assert folder.name == VERSION
