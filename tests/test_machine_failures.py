"""A rendition, a subtitle or the scrub pictures are left out only where the
file is broken in itself. A failure of the machine (no room, no memory, a tool
that was killed) fails the step, which the catalog then tries again, or has
the event wait (issue 67).

The tools are stand-ins at subprocess.run, so what is judged is what they end
with and say."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from test_catalog_away import PACKAGES, Rig, rigs
from test_hdr10 import _probe, _stream
from test_library_flow import Binaries, Share
from test_missing_rendition import done  # noqa: F401  (a fixture)

from packager import machine
from packager import packager as pk
from packager.machine import NotReady

_FFMPEG, _FFPROBE = pk._run_ffmpeg_capturing, pk._ffprobe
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


@pytest.mark.parametrize("code", [2, -signal.SIGKILL], ids=["no-room", "killed"])
def test_67_vobsubs_of_a_run_the_machine_ended_are_not_taken(
    code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mkvextract writes as it reads: what it leaves of a pair is cut off."""
    ident = ('{"container": {"recognized": true, "type": "Matroska"}, "tracks": '
             '[{"id": 1, "properties": {"codec_id": "S_VOBSUB"}}]}')

    def run(args, **kwargs):
        if args[0] == "mkvmerge":
            return subprocess.CompletedProcess(args, 0, ident, "")
        for name in ("0.idx", "0.sub"):
            (Path(kwargs["cwd"]) / name).write_bytes(b"cut")
        return subprocess.CompletedProcess(
            args, code, f"Error: {NO_ROOM}" if code > 0 else "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(pk.shutil, "which", lambda name: name)
    with pytest.raises(pk.PackageError):
        _track(tmp_path, "dvd_subtitle")
