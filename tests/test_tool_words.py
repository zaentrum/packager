"""A tool may end well and say only on stderr that a read of its failed. Every
run that reads a file is judged in one place (machine.run_tool), by the whole
of what it says, whatever it ends with: the storage's words are waited for, and
nothing of that run is kept."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from test_hdr10 import _probe, _stream

from packager import hdr10, records
from packager import packager as pk
from packager.machine import NotReady

EIO = os.strerror(errno.EIO)
# ffmpeg 7 and later, of a file whose storage failed half-way; it ends at 0.
READ_ERROR = ("[in#0/matroska,webm @ 0x1] Read error\n"
              f"[in#0/matroska,webm @ 0x2] Error during demuxing: {EIO}\n")
ATTACHMENT = ("[matroska,webm @ 0x1] Read error at pos. 4782883 (0x48fb23)\n"
              "[matroska,webm @ 0x1] incomplete attachment\n")
# What may follow it: more than a step's details or a log line keeps.
TAIL = "[hevc @ 0x3] Could not find ref with POC 12\n" * 30


def _says(mp: pytest.MonkeyPatch, stderr: str = READ_ERROR, *, stdout: str = "", code: int = 0,
          writes: bool = False) -> list[list[str]]:
    """Every tool ends with `code` and says `stderr`; with `writes`, its
    outputs are there all the same. Returns the runs."""
    ran: list[list[str]] = []

    def run(args, **kwargs):
        ran.append(list(args))
        if writes:
            for i, a in enumerate(args):
                if i and args[i - 1] != "-i" and a.endswith((".vtt", ".ass", ".jpg", ".mp4")):
                    Path(a.replace("%04d", "0000")).write_bytes(b"WEBVTT\n")
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, args, stdout, stderr)
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    mp.setattr(subprocess, "run", run)
    return ran


def _file(tmp_path: Path, name: str = "a.mkv") -> Path:
    path = tmp_path / name
    path.write_bytes(b"x")
    return path


def _with_tracks(*codecs: str) -> pk._Probe:
    return replace(_probe(_stream(None)), subtitles=[
        {"index": i + 1, "codec_type": "subtitle", "codec_name": c} for i, c in enumerate(codecs)])


def _tracks(tmp_path: Path, *codecs: str) -> None:
    pk._extract_subtitles(_file(tmp_path), _with_tracks(*codecs), tmp_path / "subs")


PROBED = json.dumps({"format": {"duration": "60", "format_name": "matroska,webm"},
                     "streams": [{"index": 0, "codec_type": "video", "codec_name": "hevc",
                                  "width": 1920, "height": 1080}]})

# Each run that reads a file: what calls it, and what the tool prints besides.
RUNS: dict[str, tuple[Callable[[Path], object], str]] = {
    "probe": (lambda tmp: pk._ffprobe(_file(tmp)), PROBED),
    "needs-encode": (lambda tmp: pk.needs_encode(_file(tmp)), PROBED),
    "source-record": (lambda tmp: records.probe_original(_file(tmp)), PROBED),
    "hdr10-stream": (lambda tmp: hdr10.of_original(_file(tmp)), '{"streams": []}'),
    "hdr10-frames": (lambda tmp: hdr10.of_original(_file(tmp), {}, 0), '{"frames": [{}]}'),
    "fonts": (lambda tmp: pk._font_attachments(_file(tmp), []), '{"streams": []}'),
    "font-dump": (lambda tmp: pk._dump_attachments(str(_file(tmp)), {3: tmp / "font-3"}), ""),
    "extradata": (lambda tmp: pk._codec_private(_file(tmp), 0), '{"streams": []}'),
    "hvcc": (lambda tmp: pk._whole_hvcc(_file(tmp), 0, tmp / "record.mp4"), ""),
    "first-packets": (lambda tmp: pk._first_packets_differ(str(_file(tmp)), "concat:x"),
                      '{"packets": [], "streams": []}'),
    "copy-off": (lambda tmp: pk._head_copy_off(_file(tmp), _probe(_stream(None))),
                 '{"streams": []}'),
    "audio-timing": (lambda tmp: pk._audio_timing(_file(tmp), "a:0"), '{"streams": []}'),
    "loudness": (lambda tmp: pk._measure_loudness(_file(tmp)), ""),
    "makeup": (lambda tmp: pk._lift_makeup(_file(tmp), 3.0, -20.0), ""),
    "shaka": (lambda tmp: pk._run_shaka(["packager"], tmp, "media"), ""),
}


@pytest.mark.parametrize("code", [0, 1], ids=["ends-well", "fails"])
@pytest.mark.parametrize("what", list(RUNS))
def test_a_run_that_says_a_read_failed_is_waited_for(
    what: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    call, printed = RUNS[what]
    _says(monkeypatch, READ_ERROR + TAIL, stdout=printed, code=code)
    with pytest.raises(NotReady, match="Read error"):
        call(tmp_path)


@pytest.mark.parametrize("said", [
    "[matroska] Read error\n", "[matroska] incomplete attachment\n",
    f"a.mkv: {EIO}\n", f"a.mkv: {os.strerror(errno.ESTALE)}\n",
    f"a.mkv: {os.strerror(errno.ETIMEDOUT)}\n",
], ids=["read-error", "attachment", "eio", "estale", "timeout"])
def test_each_of_the_words_is_seen(
    said: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, said, stdout=PROBED)
    with pytest.raises(NotReady, match=said.split(": ")[-1].split("] ")[-1].strip()):
        pk._ffprobe(_file(tmp_path))


def test_the_probe_of_a_source_record_asks_to_be_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record logic's own probe says `-v quiet`: ffprobe then says nothing of a read that
    failed."""
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, PROBED, "" if "quiet" in args else READ_ERROR)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(NotReady, match="Read error"):
        records.probe_original(_file(tmp_path))


def test_what_a_file_is_called_and_says_of_itself_is_not_the_tool_speaking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At ffmpeg's own log level its stderr repeats the file's name and tags."""
    said = ("Input #0, matroska,webm, from '/media/Read error.mkv':\n"
            "  Metadata:\n"
            f"    title           : {EIO}\n"
            "                    : incomplete attachment\n"
            "Output #0, null, to 'Read error':\n")
    _says(monkeypatch, said, stdout=PROBED)
    assert pk._ffprobe(_file(tmp_path)).video["codec_name"] == "hevc"


@pytest.mark.parametrize("codecs", [["subrip"], ["subrip", "subrip"], ["ass"],
                                    ["hdmv_pgs_subtitle"]],
                         ids=["alone", "in-the-pass", "styled", "pictures"])
def test_a_track_a_run_cut_short_is_never_kept(
    codecs: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, writes=True)
    with pytest.raises(NotReady, match="Read error"):
        _tracks(tmp_path, *codecs)


def test_a_styled_copy_a_run_cut_short_is_never_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[int] = []

    def run(args, **kwargs):
        ran.append(1)
        for i, a in enumerate(args):
            if i and args[i - 1] != "-i" and a.endswith((".vtt", ".ass")):
                Path(a).write_bytes(b"WEBVTT\n")
        if len(ran) == 1:               # the pass fails for the file's sake
            return subprocess.CompletedProcess(args, 1, "", "Invalid data found\n")
        return subprocess.CompletedProcess(args, 0, "", READ_ERROR if len(ran) == 3 else "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(NotReady, match="Read error"):
        _tracks(tmp_path, "ass")


@pytest.mark.parametrize("tool", ["mkvmerge", "mkvextract"])
def test_mkvtoolnix_says_it_on_stdout(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = {"container": {"recognized": True, "supported": True, "type": "Matroska"},
              "tracks": [{"id": 1, "type": "subtitles", "properties": {"codec_id": "S_VOBSUB"}}]}

    def run(args, **kwargs):
        said = f"Warning: {EIO}\n" if args[0] == tool else ""
        if args[0] == "mkvmerge":
            return subprocess.CompletedProcess(args, 0, said + json.dumps(listed), "")
        for spec in args[3:]:
            name = Path(kwargs["cwd"]) / spec.split(":", 1)[1]
            name.write_bytes(b"x")
            name.with_suffix(".idx").write_bytes(b"x")
        return subprocess.CompletedProcess(args, 1, said, "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(pk, "_shift_vobsub", lambda *_args: None)
    with pytest.raises(NotReady, match=EIO):
        _tracks(tmp_path, "dvd_subtitle")


def test_a_font_a_run_could_not_read_whole_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    font = {"index": 3, "codec_type": "attachment", "extradata_size": 4,
            "tags": {"filename": "a.ttf", "mimetype": "font/ttf"}}

    def run(args, **kwargs):
        if args[0] == "ffprobe":
            return subprocess.CompletedProcess(args, 0, json.dumps({"streams": [font]}), "")
        (tmp_path / "font-3").write_bytes(b"\x00\x01\x00\x00")     # all of its four bytes
        return subprocess.CompletedProcess(args, 0, "", ATTACHMENT)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(NotReady, match="Read error"):
        pk._extract_fonts(_file(tmp_path), tmp_path / "subs", tmp_path, [])
    assert not (tmp_path / "subs").exists()


def test_scrub_previews_of_half_a_film_are_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "trickplay").mkdir()
    _says(monkeypatch, writes=True)
    with pytest.raises(NotReady, match="Read error"):
        pk._generate_trickplay(_file(tmp_path), replace(_probe(_stream(None)), duration_ms=60000),
                               tmp_path / "trickplay")


def test_a_lift_the_storage_fails_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed lift costs its track the lift only; a failing storage is no lift's doing."""
    probe = replace(_probe(_stream(None)), audio=[{"index": 1, "codec_type": "audio"}])
    _says(monkeypatch)
    with pytest.raises(NotReady, match="Read error"):
        pk._lift_stereo(probe, {0: _file(tmp_path, "stereo0.nut")}, tmp_path / "t.mp4", -20.0)


def test_the_proof_of_a_head_that_the_storage_fails_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing in the proof fails a package: a failing storage is waited for all the same."""
    monkeypatch.setattr(pk, "_whole_hvcc", lambda *_args: b"record")
    monkeypatch.setattr(pk, "_matroska_head", lambda *_args: 10)
    _says(monkeypatch, stdout='{"packets": [], "streams": []}')
    with pytest.raises(NotReady, match="Read error"):
        pk._whole_record_input(_file(tmp_path), 0, tmp_path, "v0")


def test_the_catalogs_source_block_is_left_out_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is asked once the package is in its place: a wait would build it again."""
    _says(monkeypatch, stdout=PROBED)
    assert pk.probe_source(_file(tmp_path)) == {}


def test_the_wait_goes_on_while_the_file_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _says(monkeypatch, stdout=PROBED)
    away = [f"{EIO}: a.mkv"]
    monkeypatch.setattr("packager.machine.storage_fails", lambda _path: away[0] if away else None)
    with pytest.raises(NotReady) as waits:
        pk._ffprobe(_file(tmp_path))
    assert waits.value.moment and waits.value.still() == f"{EIO}: a.mkv"
    away.clear()
    assert waits.value.still() is None
