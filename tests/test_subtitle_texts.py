"""A subtitle's hard space, which came out in the WebVTT copy as the two
characters \\h. The cases with real ffmpeg skip without it, the one that
packages also without shaka-packager."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from packager import packager as pk

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg on PATH")
needs_packaging = pytest.mark.skipif(
    any(shutil.which(b) is None for b in ("ffmpeg", "ffprobe", "packager")),
    reason="needs ffmpeg/ffprobe and shaka-packager on PATH",
)

ITEM = "c0ffee00-0000-4000-8000-000000000063"
NB = "\u00a0"


def _script(*texts: str, version: str = "v4.00+") -> str:
    first, none = ("Layer", "0") if version == "v4.00+" else ("Marked", "Marked=0")
    return (f"[Script Info]\nScriptType: {version}\n\n[Events]\nFormat: {first}, Start, End, "
            "Style, Name, MarginL, MarginR, MarginV, Effect, Text\n") + "".join(
        f"Dialogue: {none},0:00:0{i}.00,0:00:0{i}.80,Default,,0,0,0,,{text}\n"
        for i, text in enumerate(texts, 1))


def _srt(*texts: str) -> str:
    return "".join(f"{i}\n00:00:0{i},000 --> 00:00:0{i},800\n{text}\n\n"
                   for i, text in enumerate(texts, 1))


def _webvtt(*texts: str) -> str:
    """A WebVTT file of these texts, as ffmpeg writes one."""
    return "WEBVTT\n" + "".join(f"\n00:0{i}.000 --> 00:0{i}.800\n{text}\n"
                                for i, text in enumerate(texts, 1))


def _convert(tmp_path: Path, name: str, raw: bytes, shift: float = 0.0) -> str:
    (tmp_path / name).write_bytes(raw)
    subs = tmp_path / "subs"
    entries = pk._convert_subtitle_files(
        [pk._SubtitleFile(tmp_path / name, "eng", "", False)], subs, tmp_path,
        first=0, shift=shift)
    assert [e["id"] for e in entries] == ["sub0"]
    assert (tmp_path / name).read_bytes() == raw     # the file is only read
    return (subs / "0.vtt").read_bytes().decode("utf-8")


# ------------------------------------------------------------- hard spaces

@needs_ffmpeg
@pytest.mark.parametrize(("name", "version"), [("movie.en.ass", "v4.00+"),
                                               ("movie.en.ssa", "v4.00")])
def test_a_scripts_hard_space_is_a_no_break_space(
    tmp_path: Path, name: str, version: str,
) -> None:
    # Between words, at both ends, alone, and on a line of its own.
    body = _script(r"A\hB", r"\hC\h", r"{\i1}D\h\hE{\i0}", r"F\N\h\NG", version=version)
    got = _convert(tmp_path, name, body.encode("utf-8"))
    assert got == _webvtt(f"A{NB}B", f"{NB}C{NB}", f"<i>D{NB}{NB}E</i>", f"F\n{NB}\nG")
    assert (tmp_path / "subs" / "0.ass").read_bytes() == body.encode("utf-8")


@needs_ffmpeg
def test_a_webvtt_files_no_break_space_is_one_and_its_backslash_h_stays(tmp_path: Path) -> None:
    body = _webvtt("A&nbsp;B", r"C\hD", "&nbsp;E&nbsp;", "F\n&nbsp;\nG", f"H{NB}I")
    # The text's own \h: ffmpeg's WebVTT reader has always put a U+2060 after
    # its backslash, which shows nothing.
    assert _convert(tmp_path, "movie.en.vtt", body.encode("utf-8")) == _webvtt(
        f"A{NB}B", "C\\\u2060hD", f"{NB}E{NB}", f"F\n{NB}\nG", f"H{NB}I")


@needs_ffmpeg
def test_an_srt_files_backslash_h_is_its_own_text(tmp_path: Path) -> None:
    body = _srt(r"A\hB")
    assert _convert(tmp_path, "movie.en.srt", body.encode("utf-8")) == _webvtt(r"A\hB")


# ----------------------------------------------------- the source's tracks

def _clip(path: Path) -> Path:
    """A short H.264 clip with an ASS, a WebVTT and an SRT track, each stored
    as its file has it."""
    (path / "s.ass").write_text(_script(r"A\hB", r"\h"), encoding="utf-8")
    (path / "s.vtt").write_text(_webvtt("C&nbsp;D", r"E\hF"), encoding="utf-8")
    (path / "s.srt").write_text(_srt(r"F\hG", "H"), encoding="utf-8")
    src = path / "clip.mkv"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
         "-i", str(path / "s.ass"), "-i", str(path / "s.vtt"), "-i", str(path / "s.srt"),
         "-map", "0:v", "-map", "1:a", "-map", "2", "-map", "3", "-map", "4",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "48",
         "-c:a", "aac", "-c:s", "copy", str(src)], check=True)
    return src


@needs_packaging
def test_a_packaged_title_shows_each_tracks_text(tmp_path: Path, monkeypatch) -> None:
    src = _clip(tmp_path)
    monkeypatch.setattr(pk, "PACKAGES_ROOT", tmp_path / "packages")
    (tmp_path / "packages").mkdir()
    manifest = pk.package_item(
        ITEM, str(src), "movie", title="clip",
        options=pk.PackageOptions(preferred_languages=("en",), hls_subtitles=True),
    )
    root = tmp_path / "packages" / "movies" / ITEM[:2] / ITEM
    texts = [[f"A{NB}B", NB], [f"C{NB}D", "E\\\u2060hF"], [r"F\hG", "H"]]
    for sub, expected in zip(manifest["subtitles"], texts, strict=True):
        got = (root / sub["path"]).read_bytes().decode("utf-8")
        blocks = got.rstrip("\n").split("\n\n")[1:]
        assert [block.partition("\n")[2] for block in blocks] == expected
        shown = "".join(p.read_bytes().decode("utf-8")
                        for p in sorted((root / sub["hls"]).glob("seg-*.vtt")))
        assert expected[0] in shown, sub["id"]
    # A cue of a hard space alone shows nothing.
    assert [(s["cues"], s["emptyCues"]) for s in manifest["subtitles"]] == [(2, 1), (2, 0), (2, 0)]
    styled = (root / manifest["subtitles"][0]["styled"]["path"]).read_text(encoding="utf-8")
    assert r",,A\hB" in styled and r",,\h" in styled and NB not in styled
