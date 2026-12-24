"""A subtitle line that begins with a line break, or has two in a row: ffmpeg
writes it into the WebVTT copy with an empty line in it, which ends a WebVTT
cue. No cue's text in a package's subs/N.vtt holds one (_join_cue_text), and
a WebVTT subtitle without an HLS rendition is said in the step's details. The
cases with real ffmpeg skip without it, those that package also without
shaka-packager."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from packager import packager as pk
from packager import worker

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg on PATH")
needs_packaging = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager")),
    reason="needs ffmpeg/ffprobe and shaka-packager on PATH",
)

ITEM = "c0ffee00-0000-4000-8000-000000000058"


def _joined(tmp_path: Path, written: bytes) -> bytes:
    path = tmp_path / "0.vtt"
    path.write_bytes(written)
    pk._join_cue_text(path, 0)
    return path.read_bytes()


@pytest.mark.parametrize(("written", "expected"), [
    # A break at the start, two and three in a row, one after a tag's line.
    (b"WEBVTT\n\n00:01.000 --> 00:02.000\n\nTwo\n\n00:03.000 --> 00:04.000\nThree\n",
     b"WEBVTT\n\n00:01.000 --> 00:02.000\nTwo\n\n00:03.000 --> 00:04.000\nThree\n"),
    (b"WEBVTT\n\n00:01.000 --> 00:02.000\nTwo\n\n\nLines\n",
     b"WEBVTT\n\n00:01.000 --> 00:02.000\nTwo\nLines\n"),
    (b"WEBVTT\n\n00:01.000 --> 00:02.000\n<i>\n\n\nTwo</i>\n\n",
     b"WEBVTT\n\n00:01.000 --> 00:02.000\n<i>\nTwo</i>\n\n"),
    # Cues from an hour on, before 0 (as ffmpeg writes a time there), and
    # with settings: each still begins a cue.
    (b"WEBVTT\n\n00:-1.-200 --> 00:00.-420\n\nA\n\n00:00.-420 --> 00:01.000 line:-1\n\nB\n"
     b"\n01:00:00.000 --> 01:00:01.000\n\nC\n",
     b"WEBVTT\n\n00:-1.-200 --> 00:00.-420\nA\n\n00:00.-420 --> 00:01.000 line:-1\nB\n"
     b"\n01:00:00.000 --> 01:00:01.000\nC\n"),
    # A text that reads like a timing line, with no empty line before it:
    # the lines around it stay with the cue.
    (b"WEBVTT\n\n00:01.000 --> 00:02.000\nA\n00:05.000 --> 00:06.000\n\nB\n",
     b"WEBVTT\n\n00:01.000 --> 00:02.000\nA\n00:05.000 --> 00:06.000\nB\n"),
    # A carriage return ends a WebVTT line too.
    (b"WEBVTT\n\n00:01.000 --> 00:02.000\nA\r\rB\n", b"WEBVTT\n\n00:01.000 --> 00:02.000\nA\rB\n"),
], ids=["start", "two-in-a-row", "tag", "times", "timing-like-text", "carriage-returns"])
def test_no_empty_line_within_a_cue(tmp_path: Path, written: bytes, expected: bytes) -> None:
    assert _joined(tmp_path, written) == expected


@pytest.mark.parametrize("written", [
    b"WEBVTT\n",
    b"WEBVTT\n\n00:01.000 --> 00:02.000\nOne\nline two\n\n00:03.000 --> 00:04.000\nThree\n",
    # Empty lines no text of the same cue follows: a text of breaks alone,
    # breaks at a text's end.
    b"WEBVTT\n\n00:01.000 --> 00:02.000\n\n\n\n00:03.000 --> 00:04.000\nTrail\n\n\n\n"
    b"00:05.000 --> 00:06.000\n\n\n",
    b"WEBVTT\n\n00:01.000 --> 00:02.000\n \n&nbsp;\nA\n",
], ids=["no-cue", "ordinary", "no-text-after", "blank-looking"])
def test_a_file_that_loses_no_text_is_left_as_it_is(tmp_path: Path, written: bytes) -> None:
    path = tmp_path / "0.vtt"
    path.write_bytes(written)
    before = path.stat().st_ino
    pk._join_cue_text(path, 0)
    assert (path.read_bytes(), path.stat().st_ino) == (written, before)


# ------------------------------------------------- with ffmpeg

# Each event's text in the script, and in WebVTT: a break first (with and
# without a tag before it), two in a row, inside a tag, and breaks alone.
EVENTS = [
    (r"One", "One"),
    (r"\NTwo", "Two"),
    (r"Three", "Three"),
    (r"{\an8}\NFour", "Four"),
    (r"Five\N\NLines", "Five\nLines"),
    (r"{\i1}\N\NSix{\i0}", "<i>\nSix</i>"),
    (r"\N", ""),
    (r"Last", "Last"),
]
TIMES = [f"00:{i:02d}.000 --> 00:{i:02d}.800" for i in range(1, len(EVENTS) + 1)]
CUES = list(zip(TIMES, [text for _, text in EVENTS], strict=True))


def _script(version: str = "v4.00+") -> str:
    first = "Layer" if version == "v4.00+" else "Marked"
    none = "0" if version == "v4.00+" else "Marked=0"
    return (f"[Script Info]\nScriptType: {version}\n\n[Events]\nFormat: {first}, Start, End, "
            "Style, Name, MarginL, MarginR, MarginV, Effect, Text\n") + "".join(
        f"Dialogue: {none},0:00:{i:02d}.00,0:00:{i:02d}.80,Default,,0,0,0,,{text}\n"
        for i, (text, _) in enumerate(EVENTS, 1))


# The same events in an SRT file, whose reader takes an empty line that no
# cue follows for a part of the text.
SRT = "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},800\n{text}\n\n" for i, text in enumerate(
    ["One", "\nTwo", "Three", "{\\an8}\nFour", "Five\n\nLines", "<i>\n\nSix</i>", "",
     "Last"], 1))


def _cues(vtt: str) -> list[tuple[str, str]]:
    """A WebVTT file's cues, read as a player reads them: every block an empty
    line ends is a cue, with its timing line first."""
    head, *blocks = vtt.split("\n\n")
    assert head == "WEBVTT"
    out = []
    for block in blocks:
        if not block.strip("\n"):
            continue
        timing, _, text = block.strip("\n").partition("\n")
        assert " --> " in timing, f"text that belongs to no cue: {timing!r}"
        out.append((timing, text))
    return out


def _convert(tmp_path: Path, name: str, body: str, shift: float = 0.0) -> str:
    source = tmp_path / name
    source.write_text(body, encoding="utf-8")
    subs = tmp_path / "subs"
    entries = pk._convert_subtitle_files(
        [pk._SubtitleFile(source, "eng", "", False)], subs, tmp_path, first=0, shift=shift)
    assert [e["id"] for e in entries] == ["sub0"]
    return (subs / "0.vtt").read_text(encoding="utf-8")


@needs_ffmpeg
@pytest.mark.parametrize(("name", "body"), [
    ("movie.en.ass", _script()),
    ("movie.en.ssa", _script("v4.00")),
    ("movie.en.srt", SRT),
], ids=["ass", "ssa", "srt"])
def test_every_cue_of_a_file_beside_the_original_keeps_its_text(
    tmp_path: Path, name: str, body: str,
) -> None:
    got = _cues(_convert(tmp_path, name, body))
    # A cue of breaks alone may or may not be written: what is, shows nothing.
    assert [c for c in got if c[1]] == [c for c in CUES if c[1]]
    assert [t for t, _ in got] == [t for t in TIMES if t in {t for t, _ in got}]
    if name != "movie.en.srt":
        assert [t for t, _ in got] == TIMES
        assert (tmp_path / "subs" / "0.ass").read_text(encoding="utf-8") == body


@needs_ffmpeg
def test_a_cue_taken_out_before_0_takes_its_text_with_it(tmp_path: Path) -> None:
    # Moved 4.4 s earlier: the first three cues are over before 0, the fourth
    # starts before it. Their texts are joined first, so none is left behind.
    got = _cues(_convert(tmp_path, "movie.en.ass", _script(), shift=-4.4))
    assert got[0] == ("00:00.000 --> 00:00.400", "Four")
    assert [text for _, text in got] == [text for _, text in EVENTS[3:]]


def _clip(path: Path, script: str) -> Path:
    """A short H.264 clip with the script as its ASS track, SRT's and, in an
    MP4, mov_text's beside it in the same folder."""
    (path / "s.ass").write_text(script, encoding="utf-8")
    (path / "s.srt").write_text(SRT, encoding="utf-8")
    src = path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=10",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10",
         "-i", str(path / "s.ass"), "-i", str(path / "s.srt"),
         "-map", "0:v", "-map", "1:a", "-map", "2", "-map", "3",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "48",
         "-c:a", "aac", "-c:s", "copy", "-metadata:s:s:0", "language=eng",
         "-metadata:s:s:1", "language=ger", str(src)], check=True)
    return src


def _package(tmp_path: Path, monkeypatch, src: Path) -> tuple[dict, Path, dict]:
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "packages")
    (tmp_path / "packages").mkdir()
    lacks: dict[str, list[str]] = {}
    manifest = pk.package_item(
        ITEM, str(src), "movie", title="clip", lacks=lacks,
        options=pk.PackageOptions(preferred_languages=("en",), hls_subtitles=True),
    )
    return manifest, tmp_path / "packages" / "movies" / ITEM[:2] / ITEM, lacks


def _shown(rendition: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in sorted(rendition.glob("seg-*.vtt")))


@needs_packaging
def test_a_packaged_title_has_every_word_and_every_track(tmp_path: Path, monkeypatch) -> None:
    manifest, root, lacks = _package(tmp_path, monkeypatch, _clip(tmp_path, _script()))
    subs = manifest["subtitles"]
    assert [(s["id"], s.get("hls")) for s in subs] == [("sub0", "hls/s0"), ("sub1", "hls/s1")]
    for s in subs:
        vtt = (root / s["path"]).read_text(encoding="utf-8")
        assert [c for c in _cues(vtt) if c[1]] == [c for c in CUES if c[1]]
        # The record's numbers, counted from the file: every line with text
        # counts as one (the cue of breaks alone, where written, as empty).
        assert s["cues"] - s["emptyCues"] == 7 and s["emptyCues"] <= 1
        shown = _shown(root / s["hls"])
        for word in ("One", "Two", "Three", "Four", "Five", "Lines", "Six", "Last"):
            assert word in shown, f"{s['id']}: {word}"
    master = (root / "hls" / "master.m3u8").read_text()
    assert 'URI="s0/playlist.m3u8"' in master and 'URI="s1/playlist.m3u8"' in master
    # The script keeps its breaks: the track's, as ffmpeg copies it out.
    styled = (root / subs[0]["styled"]["path"]).read_text(encoding="utf-8")
    for text, _ in EVENTS:
        assert f",,{text}\n" in styled.replace("\r\n", "\n")
    assert lacks == {}
    assert all(not key.startswith("_") for s in subs for key in s)


@needs_packaging
def test_a_rendition_that_cant_be_made_is_said_in_the_steps_details(
    tmp_path: Path, monkeypatch,
) -> None:
    run = pk._run_shaka

    def refuses(command: list[str], folder: Path, what: str) -> None:
        if what == "text s1":
            raise pk.PackageError("shaka-packager exited 1: /a/path: its own words")
        run(command, folder, what)

    monkeypatch.setattr(pk, "_run_shaka", refuses)
    manifest, root, lacks = _package(tmp_path, monkeypatch, _clip(tmp_path, _script()))
    assert lacks == {"subs_no_rendition": ["sub1"]}
    assert [s.get("hls") for s in manifest["subtitles"]] == ["hls/s0", None]
    assert all(not key.startswith("_") for s in manifest["subtitles"] for key in s)
    assert (root / "subs" / "1.vtt").is_file() and not (root / "hls" / "s1").exists()
    details = worker._details(manifest, 1.0, lacks=lacks)
    assert details.endswith(" subs_no_rendition=sub1") and "/a/path" not in details
