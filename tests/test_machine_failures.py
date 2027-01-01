"""A rendition, a subtitle or the scrub pictures are left out only where the
file is broken in itself. A failure of the machine (no room, no memory, a tool
that was killed) fails the step, which the catalog then tries again, or has
the event wait (issue 67). So do the lift of a stereo rendition's loudness and
the read of a font's signature (issue 71), as do the reads of a source
record's attachments, of a stream's decoder configuration, of a copy made
through a head, and of the temp folder's free space (issue 73), and the
write of a head and the probe of an original for its record (issue 77).

The tools are stand-ins at subprocess.run, so what is judged is what they end
with and say."""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from test_catalog_away import ALL, PACKAGES, Rig, rigs
from test_hdr10 import _probe, _stream
from test_library_flow import Binaries, Share, _raw_probe
from test_missing_rendition import done  # noqa: F401  (a fixture)
from test_nothing_lost_unsaid import FONT_ATTACHMENTS

from packager import machine, records
from packager import packager as pk
from packager.machine import NotReady

_FFMPEG, _FFPROBE = pk._run_ffmpeg_capturing, pk._ffprobe
_PREPARE = Binaries._prepare
_PREPARE_SOURCE, _PROBE_ORIGINAL = pk._prepare_source, records.probe_original
NO_ROOM = os.strerror(errno.ENOSPC)
NO_MEMORY = os.strerror(errno.ENOMEM)
BROKEN = "Invalid data found when processing input"

# What a run ends with, and says, for the machine's sake.
MACHINE = {
    "no-room": (228, f"Error writing trailer: {NO_ROOM}"),
    "quota": (1, f"Error writing trailer: {os.strerror(errno.EDQUOT)}"),
    "killed": (-signal.SIGKILL, ""),
    "stopped": (255, ""),
}

# What ffmpeg, mkvextract and shaka-packager 3.4 were seen to say of a full disk
# and of a broken input, with their exit codes.
MKV_ABORT = ("terminate called after throwing an instance of 'mtx::mm_io::read_write_x'\n"
             "  what():  reading from/writing to the file error\n")
MKV_PROGRESS = ("Extracting track 1 with the CodecID 'S_VOBSUB' to the file '0.sub'. "
                "Container format: VobSubs\nProgress: 100%\n")
MKV_REFUSED = ("Error: (mkvextract) The file 'a.mkv' could not be opened for reading: "
               "Not a valid Matroska file (no EBML head found).\n")
SHAKA_FULL = ("E1230 packager_main.cc:629] Packaging Error: 8 (PARSER_FAILURE): "
              "Cannot parse media file subs/0.vtt\n")
SHAKA_REFUSED = ("E1230 packager_main.cc:629] Packaging Error: 3 (INVALID_ARGUMENT): "
                 "Failed to detect the container type.\n")


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    # The disk the tests run on is never "short of room": the step fails.
    monkeypatch.setattr(machine, "ROOM_BYTES", 0)
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def _ends(monkeypatch: pytest.MonkeyPatch, code: int, said: str,
          which: Callable[[list[str]], bool] = lambda _args: True) -> list[list[str]]:
    """The runs `which` picks end with `code` and say `said`; returns them."""
    real, ran = subprocess.run, []

    def run(args, *rest, **kwargs):
        if not which(args):
            return real(args, *rest, **kwargs)
        ran.append(list(args))
        if code and kwargs.get("check"):
            raise subprocess.CalledProcessError(code, args, "", said)
        return subprocess.CompletedProcess(args, code, "", said)

    monkeypatch.setattr(subprocess, "run", run)
    return ran


def _remux_ends(monkeypatch: pytest.MonkeyPatch, binaries: Binaries,
                code: int, said: str) -> list[list[str]]:
    """The remux of v1, into the temporary folder, ends so."""
    fake = binaries._ffmpeg
    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", lambda label, args: (
        _FFMPEG if label == "remux v1" else fake)(label, args))
    return _ends(monkeypatch, code, said, lambda args: str(args[-1]).endswith("v1.mp4"))


def _not_done(rig: Rig, said_done: list[str]) -> None:
    assert said_done == [] and rig.catalog.steps["package"] == "failed"
    assert not rig.package_whole() and rig.catalog.rows == 0
    assert (rig.inbox / "renditions.json").is_file() and rig.broker.committed == 1


@rigs(PACKAGES)
@pytest.mark.parametrize("how", list(MACHINE))
def test_67_a_remux_the_machine_fails_fails_the_step(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch, how: str,  # noqa: F811
) -> None:
    code, said = MACHINE[how]
    if said:
        said = f"{Path(tempfile.gettempdir()) / 'v1.mp4'}: {said}"
    ran = _remux_ends(monkeypatch, rig.binaries, code, said)
    rig.run()
    assert ran and Path(ran[0][-1]).is_relative_to(tempfile.gettempdir())
    _not_done(rig, done)
    assert "the rendition v1 can't be remuxed" in rig.catalog.errors[0]


@rigs(PACKAGES)
def test_67_a_rendition_that_can_t_be_remuxed_is_left_out_and_named(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    assert _remux_ends(monkeypatch, rig.binaries, 183, BROKEN) == []
    rig.run()
    assert rig.catalog.steps["package"] == "done"
    assert [d.split()[-1] for d in done] == ["missing=v1"]


@rigs(PACKAGES)
def test_67_a_rendition_that_can_t_be_read_is_left_out_and_named(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    fake = pk._ffprobe
    monkeypatch.setattr(pk, "_ffprobe", lambda path: (
        _FFPROBE if Path(path).name == "v1.mkv" else fake)(path))
    ran = _ends(monkeypatch, 1, BROKEN, lambda args: str(args[-1]).endswith("v1.mkv"))
    rig.run()
    assert ran and rig.catalog.steps["package"] == "done"
    assert [d.split()[-1] for d in done] == ["missing=v1"]


# ------------------------------------------------ subtitles and scrub pictures

def _source(tmp_path: Path) -> Path:
    path = tmp_path / "a.mkv"
    path.write_bytes(b"x")
    return path


def _track(tmp_path: Path, codec: str) -> list[str]:
    left_out: list[str] = []
    probe = replace(_probe(_stream(None)), subtitles=[
        {"index": 1, "codec_type": "subtitle", "codec_name": codec}])
    pk._extract_subtitles(_source(tmp_path), probe, tmp_path / "subs", left_out=left_out)
    return left_out


def _file(tmp_path: Path) -> list[str]:
    srt = tmp_path / "a.en.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello.\n")
    left_out: list[str] = []
    pk._convert_subtitle_files(pk._subtitle_files([{"path": str(srt)}], _source(tmp_path)),
                               tmp_path / "subs", tmp_path, first=0, left_out=left_out)
    return left_out


def _scrub(tmp_path: Path) -> list[str]:
    probe = replace(_probe(_stream(None)), duration_ms=60_000)    # long enough for a picture
    made = pk._generate_trickplay(_source(tmp_path), probe, tmp_path / "trickplay")
    return [] if made else ["trickplay"]


# What each leaves out of a package where the file is broken in itself.
PARTS = {
    "subtitle-track": (lambda tmp: _track(tmp, "subrip"), ["sub0"]),
    "picture-subtitles": (lambda tmp: _track(tmp, "hdmv_pgs_subtitle"), ["sub0"]),
    "subtitle-file": (_file, ["a.en.srt"]),
    "scrub-pictures": (_scrub, ["trickplay"]),
}


@pytest.mark.parametrize("how", list(MACHINE))
@pytest.mark.parametrize("part", list(PARTS))
def test_67_a_part_the_machine_fails_fails_the_run(
    part: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ends(monkeypatch, *MACHINE[how])
    with pytest.raises(pk.PackageError):
        PARTS[part][0](tmp_path)


@pytest.mark.parametrize("part", list(PARTS))
def test_67_a_part_without_memory_is_waited_for(
    part: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ends(monkeypatch, 244, f"Error while filtering: {NO_MEMORY}")
    with pytest.raises(NotReady, match="no memory"):
        PARTS[part][0](tmp_path)


@pytest.mark.parametrize("code", [183, -signal.SIGSEGV], ids=["refused", "crashed"])
@pytest.mark.parametrize("part", list(PARTS))
def test_67_a_part_that_is_broken_in_itself_is_left_out(
    part: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ends(monkeypatch, code, BROKEN)
    make, lacked = PARTS[part]
    assert make(tmp_path) == lacked


def _disk_is_full(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """No file can be written in `folder` or below it from now on."""
    real = tempfile.TemporaryFile

    def temporary(*args, **kwargs):
        if Path(kwargs.get("dir") or "/").is_relative_to(folder):
            raise OSError(errno.ENOSPC, NO_ROOM)
        return real(*args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryFile", temporary)


def _mkvextract(monkeypatch: pytest.MonkeyPatch, code: int, out: str, err: str,
                sizes: tuple[int, int], then: Callable[[], None] = lambda: None) -> None:
    """mkvextract writes a .idx and a .sub of `sizes` bytes and ends so."""
    ident = json.dumps({"container": {"recognized": True, "type": "Matroska"},
                        "tracks": [{"id": 1, "properties": {"codec_id": "S_VOBSUB"}}]})

    def run(args, **kwargs):
        if args[0] == "mkvmerge":
            return subprocess.CompletedProcess(args, 0, ident, "")
        for name, size in zip(("0.idx", "0.sub"), sizes, strict=True):
            (Path(kwargs["cwd"]) / name).write_bytes(b"#" * size)
        then()
        return subprocess.CompletedProcess(args, code, out, err)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(pk.shutil, "which", lambda name: name)


@pytest.mark.parametrize(("code", "out", "err", "sizes", "full"), [
    (-signal.SIGABRT, MKV_PROGRESS, MKV_ABORT, (0, 16384), True),
    (-signal.SIGABRT, MKV_PROGRESS, MKV_ABORT, (0, 16384), False),
    (-signal.SIGKILL, MKV_PROGRESS, "", (275, 2048), False),
    (0, MKV_PROGRESS, "", (0, 2048), True),
    (0, MKV_PROGRESS, "", (100, 2048), True),
], ids=["abort-full", "abort-write", "killed", "ends-0-empty-full", "ends-0-cut-off-full"])
def test_67_vobsubs_of_a_run_the_machine_ended_are_not_taken(
    code: int, out: str, err: str, sizes: tuple[int, int], full: bool,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mkvextract writes as it reads: what it leaves of a pair is cut off."""
    _mkvextract(monkeypatch, code, out, err, sizes,
                lambda: _disk_is_full(monkeypatch, tmp_path) if full else None)
    with pytest.raises(pk.PackageError):
        _track(tmp_path, "dvd_subtitle")


@pytest.mark.parametrize(("code", "out", "err"), [
    (2, MKV_REFUSED, ""),
    (-signal.SIGABRT, MKV_PROGRESS, ""),
], ids=["refused", "crashed"])
def test_67_vobsubs_mkvextract_can_t_read_are_left_out_without_a_pair(
    code: int, out: str, err: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mkvextract(monkeypatch, code, out, err, (275, 2048))
    assert _track(tmp_path, "dvd_subtitle") == ["sub0"]
    assert list((tmp_path / "subs").iterdir()) == []


# ----------------------------------------------------- the text renditions

def _rendition(tmp_path: Path) -> dict:
    (tmp_path / "subs").mkdir()
    (tmp_path / "subs" / "0.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello.\n")
    entry = {"id": "sub0", "path": "subs/0.vtt", "format": "webvtt", "language": "eng",
             "title": "", "visible": True, "forced": False, "default": False}
    pk._package_text_tracks([entry], tmp_path, 6)
    return entry


def test_67_a_text_rendition_on_a_full_disk_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shaka-packager doesn't say that the disk is full."""
    _ends(monkeypatch, 2, SHAKA_FULL)
    _disk_is_full(monkeypatch, tmp_path)
    with pytest.raises(pk.PackageError, match=NO_ROOM):
        _rendition(tmp_path)


def test_67_a_text_rendition_shaka_refuses_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ends(monkeypatch, 2, SHAKA_REFUSED)
    assert _rendition(tmp_path)["_no_rendition"]


def test_67_a_text_rendition_without_a_process_to_be_had_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(args, **kwargs):
        raise BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN))

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(NotReady):
        _rendition(tmp_path)


def test_67_a_255_that_says_not_permitted_is_no_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ends(monkeypatch, 255, f"Error opening input files: {os.strerror(errno.EPERM)}")
    assert _file(tmp_path) == ["a.en.srt"]


# ------------------------------------------------------------------- fonts

@pytest.mark.parametrize("tool", ["ffprobe", "ffmpeg"])
def test_67_fonts_of_a_killed_tool_fail_the_run(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    font = {"index": 2, "codec_type": "attachment", "extradata_size": 100,
            "tags": {"mimetype": "font/ttf", "filename": "a.ttf"}}

    def run(args, **kwargs):
        if args[0] == "ffprobe" and tool == "ffmpeg":
            return subprocess.CompletedProcess(args, 0, json.dumps({"streams": [font]}), "")
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(-signal.SIGKILL, args, "", "")
        return subprocess.CompletedProcess(args, -signal.SIGKILL, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(pk.PackageError, match="killed"):
        pk._extract_fonts(_source(tmp_path), tmp_path / "subs", tmp_path)


# ------------------------------------------- the stereo rendition's loudness

# The runs of one track's lift, in their order.
LIFT = ("measure", "make-up", "encode", "check", "timing")


def _place(args: list[str]) -> str:
    if args[0] == "ffprobe":
        return "timing"
    if "-filter_complex" in args:
        return "make-up"
    if "-c:a" in args:
        return "encode"
    return "check" if any(str(a).endswith(".mp4") for a in args) else "measure"


def _summary(integrated: float) -> str:
    return f"Summary:\n  I: {integrated} LUFS\n  LRA: 5.0 LU\n  True peak:\n  Peak: -3.0 dBFS\n"


def _lifting(monkeypatch: pytest.MonkeyPatch, place: str, code: int, said: str) -> list[str]:
    """A quiet track's lift whose run at `place` ends with `code` and says
    `said`, the runs before it well. Returns the places run."""
    real, ran = subprocess.run, []

    def run(args, *rest, **kwargs):
        if not any(str(a).endswith((".nut", "stereo0.mp4", "transmux.mp4")) for a in args):
            return real(args, *rest, **kwargs)
        at = _place(list(map(str, args)))
        ran.append(at)
        if at == place:
            if code and kwargs.get("check"):
                raise subprocess.CalledProcessError(code, args, "", said)
            return subprocess.CompletedProcess(args, code, "", said)
        if at == "timing":
            stream = {"time_base": "1/48000", "start_pts": 0, "duration_ts": 2880000,
                      "nb_frames": "2812"}
            return subprocess.CompletedProcess(args, 0, json.dumps({"streams": [stream]}), "")
        if at == "make-up":
            found = "".join(f"[ebur128@probe{n} @ 0x1] {_summary(i)}"
                            for n, i in enumerate((-26.0, -18.0)))
            return subprocess.CompletedProcess(args, 0, "", found)
        if at == "encode":
            Path(args[-1]).write_bytes(b"x")
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "out_time_us=60000000\n",
                                           _summary(-20.0 if at == "check" else -33.0))

    monkeypatch.setattr(subprocess, "run", run)
    return ran


def _lift(folder: Path) -> str:
    signal_ = folder / "stereo0.nut"
    signal_.write_bytes(b"x")
    probe = _probe(_stream(None))
    probe = replace(probe, audio=[{"index": 1, "codec_type": "audio", "channels": 2}])
    return pk._lift_stereo(probe, {0: signal_}, folder / "transmux.mp4", -20.0)[0][0]


def test_issue_71_the_lift_s_stand_in_lifts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _lifting(monkeypatch, "none", 0, "")
    assert _lift(tmp_path) == pk.LIFTED
    assert tuple(ran) == (*LIFT, "timing")        # the lifted one's, then the one before


@pytest.mark.parametrize("how", list(MACHINE))
@pytest.mark.parametrize("place", LIFT)
def test_issue_71_a_lift_the_machine_fails_fails_the_run(
    place: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if (place, how) == ("timing", "stopped"):
        pytest.skip("255 is ffmpeg's end for a signal, not ffprobe's")
    _lifting(monkeypatch, place, *MACHINE[how])
    with pytest.raises(pk.PackageError):
        _lift(tmp_path)


@pytest.mark.parametrize("place", LIFT)
def test_issue_71_a_lift_without_memory_is_waited_for(
    place: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lifting(monkeypatch, place, 244, f"Error while filtering: {NO_MEMORY}")
    with pytest.raises(NotReady, match="no memory"):
        _lift(tmp_path)


@pytest.mark.parametrize("code", [183, -signal.SIGSEGV], ids=["refused", "crashed"])
@pytest.mark.parametrize("place", LIFT)
def test_issue_71_a_lift_that_fails_for_the_sound_keeps_the_rendition(
    place: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _lifting(monkeypatch, place, code, BROKEN)
    assert _lift(tmp_path) == pk.SKIPPED


@rigs(PACKAGES)
@pytest.mark.parametrize("place", LIFT)
def test_issue_71_a_lift_with_no_room_leaves_the_step_not_done(
    rig: Rig, place: str, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    def prepare(src, probe, tmpdir: Path, **kw):
        transmuxed, audio, surround = _PREPARE(src, probe, tmpdir, **kw)
        audio[0]["_lift"] = _lift(tmpdir)
        return transmuxed, audio, surround

    monkeypatch.setattr(pk, "_prepare_source", prepare)
    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", lambda label, args, **kw: (
        _FFMPEG if label.startswith("stereo") else rig.binaries._ffmpeg)(label, args, **kw))
    ran = _lifting(monkeypatch, place, 228, f"Error writing trailer: {NO_ROOM}")
    rig.run()
    assert place in ran
    _not_done(rig, done)
    assert NO_ROOM in rig.catalog.errors[0]


# ----------------------------------------------------- a font's signature

# An attachment only its first bytes can tell for a font.
UNNAMED = {"index": 2, "codec_type": "attachment", "extradata_size": 4, "tags": {}}


def _signature(monkeypatch: pytest.MonkeyPatch, code: int, said: str,
               written: bytes = b"") -> list[list[str]]:
    """attachment_heads gets no first bytes; the run that looks again writes
    `written` of them, ends with `code` and says `said`."""
    real, ran = subprocess.run, []

    def run(args, *rest, **kwargs):
        if args[0] == "ffprobe" and "t" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps({"streams": [UNNAMED]}), "")
        dump = next((i for i, a in enumerate(args) if str(a).startswith("-dump_attachment:")), None)
        if dump is None:
            return real(args, *rest, **kwargs)
        ran.append(list(args))
        if written:
            Path(args[dump + 1]).write_bytes(written)
        return subprocess.CompletedProcess(args, code, "", said)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(pk.rec, "attachment_heads", lambda _path, _probe: {})
    return ran


def _fonts_of(tmp_path: Path) -> tuple[list[str], list[str]]:
    left_out: list[str] = []
    out = pk._extract_fonts(_source(tmp_path), tmp_path / "subs", tmp_path, left_out)
    return [f["path"] for f in out], left_out


@pytest.mark.parametrize("how", list(MACHINE))
def test_issue_71_a_signature_the_machine_fails_to_read_fails_the_run(
    how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signature(monkeypatch, *MACHINE[how])
    with pytest.raises(pk.PackageError):
        _fonts_of(tmp_path)


def test_issue_71_a_signature_read_on_a_full_disk_that_ends_well_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signature(monkeypatch, 0, "")
    _disk_is_full(monkeypatch, tmp_path)
    monkeypatch.setattr(tempfile, "mkdtemp", lambda *a, **kw: str(tmp_path))
    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", lambda _self: None)
    with pytest.raises(pk.PackageError, match=NO_ROOM):
        _fonts_of(tmp_path)


def test_issue_71_a_signature_without_memory_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signature(monkeypatch, 244, f"Error while filtering: {NO_MEMORY}")
    with pytest.raises(NotReady, match="no memory"):
        _fonts_of(tmp_path)


@pytest.mark.parametrize("code", [183, -signal.SIGSEGV], ids=["refused", "crashed"])
def test_issue_71_an_attachment_broken_in_itself_is_left_out_and_named(
    code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _signature(monkeypatch, code, BROKEN) == []
    assert _fonts_of(tmp_path) == ([], ["stream2"])


def test_issue_71_a_signature_that_a_second_read_gets_is_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _signature(monkeypatch, 0, "", b"\x00\x01\x00\x00")
    assert _fonts_of(tmp_path) == (["subs/fonts/0.ttf"], [])


def test_issue_71_a_storage_that_fails_the_second_read_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It goes away while the run reads: the tool says no more than that the
    file is not there."""
    ran = _signature(monkeypatch, 254, f"a.mkv: {os.strerror(errno.ENOENT)}")
    monkeypatch.setattr(pk, "storage_fails",
                        lambda _path: os.strerror(errno.EIO) if ran else None)
    with pytest.raises(NotReady, match=os.strerror(errno.EIO)):
        _fonts_of(tmp_path)


@rigs(PACKAGES)
def test_issue_71_a_signature_with_no_room_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(pk, "_font_attachments", FONT_ATTACHMENTS)
    ran = _signature(monkeypatch, 228, f"Error writing trailer: {NO_ROOM}")
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "attachments can't be read" in rig.catalog.errors[0]


# ------------------------------------------ the other reads of a run (issue 73)

@rigs([kind for kind in PACKAGES if kind.endswith("v2")])
def test_issue_73_a_record_s_read_of_a_font_that_is_killed_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    raw = _raw_probe(rig.binaries.codec)
    raw["streams"] = [*raw["streams"], UNNAMED]
    monkeypatch.setattr(records, "probe_original", _PROBE_ORIGINAL)
    monkeypatch.setattr(records, "_probe_verbatim", lambda _path: raw)
    monkeypatch.setattr(records.rec, "ffprobe_version", lambda: "ffprobe version 7.1")
    ran = _signature(monkeypatch, -signal.SIGKILL, "")
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


def test_issue_73_a_record_s_read_of_a_font_over_its_time_gets_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(records, "_probe_verbatim", lambda _path: {"streams": [UNNAMED]})
    _signature(monkeypatch, 0, "")
    monkeypatch.setattr(pk, "_dump_attachments", lambda _source, _dumps:
                        subprocess.CompletedProcess([], -1, "", "ran over 300 s: killed"))
    with pytest.raises(pk.PackageError, match="no record this time"):
        records.probe_original(_source(tmp_path))


@rigs(PACKAGES)
def test_issue_73_a_killed_read_of_a_decoder_configuration_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    ran = _ends(monkeypatch, -signal.SIGKILL, "", lambda args: "-show_data" in args)
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


@rigs(PACKAGES)
def test_issue_73_a_killed_look_at_a_copy_made_through_a_head_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(pk, "_hevc_input", lambda *_args, **_kw: ("concat:head|rest", []))
    ran = _ends(monkeypatch, -signal.SIGKILL, "", lambda args: "stream=duration" in args)
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


@rigs(PACKAGES)
def test_issue_73_a_temp_folder_that_can_t_be_read_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    real, asked = pk.shutil.disk_usage, []

    def usage(path):
        if Path(path).name.startswith("pkg-"):
            asked.append(path)
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return real(path)

    stand_in = pk._ffprobe

    def stereo(path):                      # no surround, one track to lift
        probe = stand_in(path)
        return replace(probe, audio=[{**probe.audio[0], "channels": 2}])

    monkeypatch.setattr(pk, "_ffprobe", stereo)
    monkeypatch.setattr(pk, "_prepare_source", _PREPARE_SOURCE)
    monkeypatch.setattr(pk.shutil, "disk_usage", usage)
    rig.run()
    assert asked
    _not_done(rig, done)
    assert os.strerror(errno.EIO) in rig.catalog.errors[0]


# ------------------------------------------- the copy through a head (issue 75)

@rigs(PACKAGES)
def test_issue_75_a_killed_copy_through_a_head_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    url = "concat:head|rest"
    monkeypatch.setattr(pk, "_hevc_input", lambda *_args, **_kw: (url, []))
    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", lambda label, args: (
        _FFMPEG if url in args else rig.binaries._ffmpeg)(label, args))
    ran = _ends(monkeypatch, -signal.SIGKILL, "", lambda args: url in args)
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


@rigs(PACKAGES)
def test_issue_75_a_killed_build_of_a_head_s_record_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(pk, "_parameter_sets_in_band_only", lambda *_args: True)
    ran = _ends(monkeypatch, -signal.SIGKILL, "",
                lambda args: str(args[-1]).endswith("-record.mp4"))
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


@rigs(PACKAGES)
def test_issue_75_a_killed_proof_of_a_head_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(pk, "_parameter_sets_in_band_only", lambda *_args: True)
    monkeypatch.setattr(pk, "_whole_hvcc", lambda *_args: b"record")
    monkeypatch.setattr(pk, "_matroska_head", lambda *_args: 10)
    ran = _ends(monkeypatch, -signal.SIGKILL, "", lambda args: "-show_data_hash" in args)
    rig.run()
    assert ran
    _not_done(rig, done)
    assert "killed" in rig.catalog.errors[0]


@pytest.mark.parametrize(("error", "raised"), [
    (errno.EDQUOT, pk.PackageError),
    (errno.EROFS, pk.PackageError),
    (errno.ENOMEM, NotReady),
], ids=["quota", "read-only", "no-memory"])
def test_issue_75_what_the_build_of_a_head_s_record_says_of_the_machine_is_seen(
    error: int, raised: type[Exception], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(args, **kwargs):               # its words as bytes unless text is asked for
        said = f"record.mp4: {os.strerror(error)}"
        raise subprocess.CalledProcessError(
            1, args, "", said if kwargs.get("text") else said.encode())

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(raised):
        pk._whole_hvcc(_source(tmp_path), 0, tmp_path / "record.mp4")


# ------------------------- a head's write and the record's probe (issue 77)

@rigs(PACKAGES)
@pytest.mark.parametrize("error", [errno.ENOSPC, errno.EIO, errno.EACCES],
                         ids=["full-disk", "unreadable", "not-allowed"])
def test_issue_77_a_head_the_machine_fails_leaves_the_step_not_done(
    rig: Rig, done: list[str], monkeypatch: pytest.MonkeyPatch, error: int,  # noqa: F811
) -> None:
    wrote: list[Path] = []

    def head(_path: Path, _record: bytes, head: Path) -> int:
        wrote.append(head)                 # reads the original, writes the head
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(pk, "_parameter_sets_in_band_only", lambda *_args: True)
    monkeypatch.setattr(pk, "_whole_hvcc", lambda *_args: b"record")
    monkeypatch.setattr(pk, "_matroska_head", head)
    rig.run()
    assert wrote
    _not_done(rig, done)
    assert os.strerror(error) in rig.catalog.errors[0]


@rigs([kind for kind in ALL if kind.endswith("v2")])
@pytest.mark.parametrize(("code", "said", "why"), [
    (-signal.SIGKILL, "", "killed"),
    (1, f"a.mkv: {NO_MEMORY}", "no memory"),
], ids=["killed", "no-memory"])
def test_issue_77_a_record_s_probe_the_machine_fails_leaves_the_step_not_done(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, code: int, said: str, why: str,
) -> None:
    monkeypatch.setattr(records, "probe_original", _PROBE_ORIGINAL)
    real, ran = subprocess.run, []

    def run(args, *rest, **kwargs):
        if "-show_chapters" not in args:
            return real(args, *rest, **kwargs)
        ran.append(args)                   # its words as bytes unless text is asked for
        out, err = ("", said) if kwargs.get("text") else (b"", said.encode())
        return subprocess.CompletedProcess(args, code, out, err)

    monkeypatch.setattr(subprocess, "run", run)
    rig.run()
    assert ran
    assert rig.catalog.steps[rig.step] == "failed" and rig.catalog.rows == 0
    assert why in rig.catalog.errors[0]
    # No memory has the event wait: the probe is made again, then given up on.
    assert (len(ran) > 1) == (why == "no memory")
