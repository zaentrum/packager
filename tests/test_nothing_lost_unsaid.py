"""What a package lacks of its original's HDR10 data, fonts and subtitles is
never lost unsaid: a tool that fails is not "there is none" — a storage that
fails it is waited for, and it is asked twice before a file is blamed —, HDR10
data that is only partly known is never recorded as complete, and the done step
names what the package lacks.

On the rig of test_catalog_away.py."""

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
from test_catalog_away import COMPLETE, ITEMS, STEP, Message, Rig
from test_hdr10 import (
    CLLI,
    FRAME_FORM,
    MATROSKA_FORM,
    MDCV,
    METADATA,
    _probe,
    _staged,
    _stream,
    init,
)
from test_interrupted import _went_well
from test_subtitle_files_away import _has_the_subtitle, _looks, _package, _rig, _said

from packager import hdr10, library, machine
from packager import packager as pk
from packager.machine import NotReady
from packager.renditions import PackageInputs, VideoInput

# Before the rig's stand-in replaces it: the test files are no films.
FONT_ATTACHMENTS = pk._font_attachments
# The real look at the first frames and the real runner, before a test stands in for them.
FRAMES_PROBE = hdr10._probe
RUN = subprocess.run
EIO = os.strerror(errno.EIO)
BROKEN = "Invalid data found when processing input"
# A run waits this often for a storage that stays away: longer than the
# packager takes a run up again for one that is gone for a moment.
WAITS = 6
# The jobs that build a package: a take-in does not.
PACKAGING = [*ITEMS, "add-v2"]


def _fails(said: str) -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(1, ["ffprobe"], "", said)


def _until_waited(rig: Rig, mp: pytest.MonkeyPatch) -> list[str]:
    """What a tool says when it fails, for as long as the storage is away, and
    what the packager's own look at the file then says: empty once the run has
    waited WAITS times."""
    away = [EIO]
    rig.broker.stop.on_wait = lambda waits: away.clear() if waits == WAITS else None
    for looks in (pk, machine):         # machine.run_tool looks for itself
        mp.setattr(looks, "storage_fails", lambda _path: away[0] if away else None, raising=False)
    return away


def _details(said: list[dict]) -> str:
    assert said[-1]["status"] == "done", said[-1]
    return said[-1]["details"]


def _failed(rig: Rig, what: str) -> None:
    """The step failed on `what`, without a wait and without a package."""
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    [error] = rig.catalog.errors
    assert what in error, error
    assert rig.catalog.steps[rig.step] == "failed" and not rig.package_whole()


# ----------------------------------------------------------------- HDR10 data

HDR10 = "the original's HDR10 metadata can't be read"
# A container that gives the mastering display alone: MaxCLL is in the frames.
HALF = [MATROSKA_FORM[1]]
FRAMES = {"frames": [{"side_data_list": [FRAME_FORM[1]]}]}


def _remux(rig: Rig) -> None:
    """The transcoder's v0 is a file of its own: the original's stream, remuxed."""
    described = rig.inbox / "renditions.json"
    handoff = json.loads(described.read_text())
    handoff["video"][0]["file"] = "v0.mkv"
    described.write_text(json.dumps(handoff))
    (rig.inbox / "v0.mkv").write_bytes(b"x")


def _hdr(rig: Rig, mp: pytest.MonkeyPatch, side_data: list | None,
         frames: Callable[[], dict] = lambda: FRAMES,
         original: Callable[[], str | None] = lambda: None, *, remuxed: bool = True) -> list[int]:
    """The job's video and its original in HDR10, the original's container
    with `side_data`, its first frames as `frames` gives them; a probe of the
    original fails with what `original` says, if anything. v0 is a remux of
    it, or itself, and takes the boxes. Returns a count of the looks at the
    frames."""
    looks: list[int] = []
    if remuxed:
        _remux(rig)
    probed, shaka = pk._ffprobe, pk._run_shaka_packager

    def ffprobe(path: Path) -> pk._Probe:
        found = probed(path)
        # An add's original is in its version folder by then.
        mine = Path(path) in (rig.share.original, rig.share.version_dir / "original.mkv")
        if mine and (said := original()) is not None:
            raise _fails(said)
        return replace(found, video={**found.video, "codec_name": "hevc",
                                     "color_transfer": "smpte2084",
                                     **({"side_data_list": side_data}
                                        if mine and side_data else {})})

    def of_frames(_args: list[str]) -> dict:
        looks.append(1)
        return frames()

    def package(primary, videos, audio, surround, out_root: Path, **kw):
        video, audio, surround = shaka(primary, videos, audio, surround, out_root, **kw)
        # As the real run ends (_run_shaka_packager), which the stand-in replaces.
        for v in videos:
            (out_root / "hls" / v.rung.id / "init.mp4").write_bytes(init())
        said = pk._write_hdr10(videos, out_root / "hls", kw["hdr10_metadata"])
        return ([{**v, **({"hdr10Metadata": True} if v["id"] in said else {})} for v in video],
                audio, surround)

    mp.setattr(pk, "_ffprobe", ffprobe)
    mp.setattr(hdr10, "_probe", of_frames)
    mp.setattr(pk, "_run_shaka_packager", package)
    return looks


def _boxes(rig: Rig) -> tuple[bool, bool, object]:
    """Whether v0's init segment holds clli and mdcv, and what the package
    says of it."""
    root, listed = _package(rig)
    segment = (root / "hls" / "v0" / "init.mp4").read_bytes()
    return CLLI in segment, MDCV in segment, listed["renditions"]["video"][0].get("hdr10Metadata")


@pytest.mark.parametrize("remuxed", [True, False], ids=["v0-remuxed", "v0-original"])
@pytest.mark.parametrize("job", PACKAGING)
def test_a_look_at_the_first_frames_that_fails_twice_never_records_half_the_data(
    job: str, remuxed: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)

    def frames() -> dict:
        raise _fails(BROKEN)

    looks = _hdr(rig, monkeypatch, HALF, frames, remuxed=remuxed)
    rig.run()
    _failed(rig, HDR10)
    assert len(looks) == 2


@pytest.mark.parametrize("job", PACKAGING)
def test_a_look_at_the_first_frames_that_fails_once_is_taken_again(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    fails = [_fails(BROKEN)]

    def frames() -> dict:
        if fails:
            raise fails.pop()
        return FRAMES

    _hdr(rig, monkeypatch, HALF, frames)
    rig.run()
    _went_well(rig)
    assert _boxes(rig) == (True, True, True)
    assert "hdr10=" not in _details(said)


@pytest.mark.parametrize("answer", [{"frames": []}, {}], ids=["none", "no-list"])
@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_look_that_gives_no_frame_is_a_failure_and_never_half_the_data(
    job: str, answer: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    looks = _hdr(rig, monkeypatch, HALF, lambda: answer)
    rig.run()
    _failed(rig, HDR10)
    assert len(looks) == 4          # two looks, each the short one and the long one


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_stream_whose_first_packets_give_no_frame_is_looked_at_further(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One cut in the middle of a group of pictures."""
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _hdr(rig, monkeypatch, HALF)
    windows: list[str] = []

    def frames(args: list[str]) -> dict:
        windows.append(args[args.index("-read_intervals") + 1])
        return FRAMES if windows[-1] == "%+#500" else {"frames": []}

    monkeypatch.setattr(hdr10, "_probe", frames)
    rig.run()
    _went_well(rig)
    assert windows == ["%+#10", "%+#500"] and _boxes(rig) == (True, True, True)
    assert "hdr10=" not in _details(said)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_storage_that_fails_the_first_frames_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)

    def frames() -> dict:
        if away:
            raise _fails(f"original.mkv: {EIO}")
        return FRAMES

    _hdr(rig, monkeypatch, HALF, frames)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    assert _boxes(rig) == (True, True, True)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_look_that_ends_well_and_says_the_storage_failed_it_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ffprobe may end at 0 with a part of what it was asked for."""
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)
    _hdr(rig, monkeypatch, HALF)

    def ran(args, **kwargs):
        if args[0] == "ffprobe" and "frame=side_data_list" in args:
            return subprocess.CompletedProcess(
                args, 0, json.dumps({} if away else FRAMES), f"a.mkv: {EIO}\n" if away else "")
        return RUN(args, **kwargs)

    monkeypatch.setattr(hdr10, "_probe", FRAMES_PROBE)
    monkeypatch.setattr(subprocess, "run", ran)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    assert _boxes(rig) == (True, True, True)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_probe_of_the_original_that_fails_twice_fails_the_step(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    _hdr(rig, monkeypatch, MATROSKA_FORM, original=lambda: BROKEN)
    rig.run()
    _failed(rig, HDR10)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_probe_of_the_original_that_the_storage_fails_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)
    _hdr(rig, monkeypatch, MATROSKA_FORM, original=lambda: away[0] if away else None)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    assert _boxes(rig) == (True, True, True)


@pytest.mark.parametrize("has", [[MATROSKA_FORM[0]], [MATROSKA_FORM[1]]],
                         ids=["light", "mastering"])
def test_half_of_the_data_of_a_stand_in_is_written_and_not_said(
    has: list[dict], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The original isn't there: what it had of the other kind isn't known."""
    monkeypatch.setattr(hdr10, "_probe", lambda _args: {"frames": [{}]})
    stream = _stream("smpte2084", side_data=has)
    inputs = PackageInputs(video=[VideoInput("v0", tmp_path / "prepared.mkv")], kind="contract")
    videos = [_staged("v0", stream)]
    got = pk._hdr10_metadata(inputs, _probe(stream), tmp_path / "gone.mkv", videos)
    assert got is not None and got.partial
    (tmp_path / "v0").mkdir()
    (tmp_path / "v0" / "init.mp4").write_bytes(init())
    assert pk._write_hdr10(videos, tmp_path, got) == set()
    written = (tmp_path / "v0" / "init.mp4").read_bytes()
    assert got.boxes() in (CLLI, MDCV) and got.boxes() in written
    # Both kinds, or the original's own answer: whole.
    both = _stream("smpte2084", side_data=MATROSKA_FORM)
    whole = pk._hdr10_metadata(inputs, _probe(both), tmp_path / "gone.mkv", videos)
    assert whole is not None and not whole.partial
    own = PackageInputs(video=[VideoInput("v0", tmp_path / "gone.mkv")], kind="original")
    alone = pk._hdr10_metadata(own, _probe(stream), tmp_path / "gone.mkv", videos)
    assert alone is not None and not alone.partial


@pytest.mark.parametrize("job", PACKAGING)
def test_data_that_is_partly_known_is_named_in_the_steps_details(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _hdr(rig, monkeypatch, MATROSKA_FORM)
    monkeypatch.setattr(pk, "_hdr10_metadata", lambda *_args: replace(METADATA, partial=True))
    rig.run()
    _went_well(rig)
    assert _details(said).endswith(" hdr10=partial"), _details(said)
    assert _boxes(rig) == (True, True, None)


@pytest.mark.parametrize("job", PACKAGING)
def test_without_the_original_and_with_neither_kind_the_step_still_says_partial(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _hdr(rig, monkeypatch, None, lambda: {"frames": [{}]})
    there = pk._is_there
    monkeypatch.setattr(pk, "_is_there", lambda what, path: what != HDR10 and there(what, path))
    rig.run()
    _went_well(rig)
    assert _details(said).endswith(" hdr10=partial"), _details(said)
    assert _boxes(rig) == (False, False, None)


def test_the_missing_files_an_earlier_packager_kept_are_still_named(tmp_path: Path) -> None:
    sentinel = tmp_path / library.SENTINEL
    sentinel.write_text(json.dumps({"handoff": "h", "subsMissing": ["a.srt", "b.srt"]}))
    assert library.lacks_of(tmp_path) == {"subs_missing": ["a.srt", "b.srt"]}
    library.note_missing(tmp_path, None, {"subs_missing": ["c.srt"]})
    assert library.lacks_of(tmp_path) == {"subs_missing": ["c.srt"]}
    library.note_missing(tmp_path, None)
    assert library.lacks_of(tmp_path) == {}
    assert "subsMissing" not in sentinel.read_text()


# ---------------------------------------------------------------------- fonts

FONT = {"index": 3, "codec_type": "attachment", "codec_name": "ttf", "extradata_size": 4,
        "tags": {"filename": "fancy.ttf", "mimetype": "application/x-truetype-font"}}


def _fonts(mp: pytest.MonkeyPatch, *, probe: Callable[[], str | None] = lambda: None,
           dump: Callable[[], str | None] = lambda: None) -> list[str]:
    """An original with one font; the probe of its attachments and the run
    that takes them out fail with what `probe` and `dump` say, if anything.
    Returns the runs there were."""
    ran: list[str] = []

    def run(args, **kwargs):
        if args[0] == "ffprobe" and args[args.index("-select_streams") + 1] == "t":
            ran.append("probe")
            if (said := probe()) is not None:
                raise _fails(said)
            return subprocess.CompletedProcess(args, 0, json.dumps({"streams": [FONT]}), "")
        return RUN(args, **kwargs)

    def take(_source: str, dumps: dict[int, Path]) -> subprocess.CompletedProcess[str]:
        ran.append("dump")
        if (said := dump()) is not None:
            return subprocess.CompletedProcess([], 1, "", said)
        for path in dumps.values():
            path.write_bytes(b"\x00\x01\x00\x00")
        return subprocess.CompletedProcess([], 0, "", "")

    mp.setattr(pk, "_font_attachments", FONT_ATTACHMENTS)
    mp.setattr(pk, "_dump_attachments", take)
    mp.setattr(subprocess, "run", run)
    return ran


def _once(said: str = BROKEN) -> Callable[[], str | None]:
    fails = [said]
    return lambda: fails.pop() if fails else None


def _font_paths(rig: Rig) -> list[str]:
    root, listed = _package(rig)
    assert all((root / f["path"]).is_file() for f in listed.get("fonts") or [])
    return [f["path"] for f in listed.get("fonts") or []]


@pytest.mark.parametrize(("what", "named"), [("probe", "unread"), ("dump", "fancy.ttf")])
@pytest.mark.parametrize("job", PACKAGING)
def test_fonts_a_tool_fails_twice_on_are_named_in_the_steps_details(
    job: str, what: str, named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    ran = _fonts(monkeypatch, **{what: lambda: BROKEN})
    rig.run()
    assert rig.broker.stop.waited == []
    _went_well(rig)
    assert ran.count(what) == 2
    assert _details(said).endswith(f" fonts_left_out={named}"), _details(said)
    assert _font_paths(rig) == []


@pytest.mark.parametrize("what", ["probe", "dump"])
@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_fonts_a_tool_fails_once_on_are_taken(
    job: str, what: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _fonts(monkeypatch, **{what: _once()})
    rig.run()
    _went_well(rig)
    assert _font_paths(rig) == ["subs/fonts/0.ttf"]
    assert "fonts_left_out" not in _details(said)


@pytest.mark.parametrize("what", ["probe", "dump"])
@pytest.mark.parametrize("job", PACKAGING)
def test_fonts_the_storage_fails_are_waited_for(
    job: str, what: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    away = _until_waited(rig, monkeypatch)
    _fonts(monkeypatch, **{what: lambda: away[0] if away else None})
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    assert "fonts_left_out" not in _details(said)
    assert _font_paths(rig) == ["subs/fonts/0.ttf"]


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_font_look_that_ends_well_and_says_the_storage_failed_it_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ffprobe may end at 0 with none of the attachments it was asked for."""
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    away = _until_waited(rig, monkeypatch)
    _fonts(monkeypatch)
    looks = subprocess.run

    def ran(args, **kwargs):
        if away and args[0] == "ffprobe" and args[args.index("-select_streams") + 1] == "t":
            return subprocess.CompletedProcess(args, 0, "{}", f"a.mkv: {EIO}\n")
        return looks(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", ran)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    assert "fonts_left_out" not in _details(said)
    assert _font_paths(rig) == ["subs/fonts/0.ttf"]


# ------------------------------------------------------------ subtitle files

def _converts(mp: pytest.MonkeyPatch, fails: Callable[[], str | None]) -> list[int]:
    """The conversion of a subtitle file fails with what `fails` says of
    ffmpeg, if anything. Returns a count of its runs."""
    runs: list[int] = []
    convert = pk._run_ffmpeg_capturing

    def ffmpeg(label: str, args: list[str]) -> None:
        if label.startswith("subtitle file"):
            runs.append(1)
            if (said := fails()) is not None:
                raise pk.PackageError(f"{label} failed: exit 1: {said}")
        convert(label, args)

    mp.setattr(pk, "_run_ffmpeg_capturing", ffmpeg)
    return runs


@pytest.mark.parametrize("job", ["item-v1", "item-v2", "add-v2"])
def test_a_subtitle_the_storage_fails_to_take_is_waited_for(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = _until_waited(rig, monkeypatch)
    _converts(monkeypatch, lambda: away[0] if away else None)
    rig.run()
    assert len(rig.broker.stop.waited) == WAITS
    _went_well(rig)
    _has_the_subtitle(rig)


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_storage_that_fails_every_run_and_reads_in_every_wait_fails_the_title(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    _converts(monkeypatch, lambda: EIO)
    rig.run()
    assert len(rig.broker.stop.waited) == 3 and rig.broker.committed == 1
    [error] = rig.catalog.errors
    assert "a subtitle file can't be converted" in error and EIO in error
    assert rig.catalog.steps[rig.step] == "failed" and not rig.package_whole()


@pytest.mark.parametrize(("number", "says"), [
    (errno.EIO, EIO), (errno.ESTALE, os.strerror(errno.ESTALE)),
    (errno.EACCES, None), (errno.ENOENT, None),
], ids=["io", "stale", "denied", "gone"])
def test_the_packagers_own_look_says_when_the_storage_fails(
    number: int, says: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a tool says may not name it; the file it read is looked at."""
    path = tmp_path / "a.mkv"
    path.write_bytes(b"x")
    assert pk.storage_fails(path) is None
    _looks(monkeypatch, path, lambda: number)
    assert pk.storage_fails(path) == (f"{says}: {path}" if says else None)
    if says:
        with pytest.raises(NotReady, match=says):
            pk._blame("x", "Invalid data found", path)


@pytest.mark.parametrize("job", ["item-v1", "item-v2", "add-v2"])
def test_a_subtitle_ffmpeg_fails_twice_on_is_named_in_the_steps_details(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    runs = _converts(monkeypatch, lambda: BROKEN)
    rig.run()
    _went_well(rig)
    assert len(runs) == 2 and _package(rig)[1]["subtitles"] == []
    assert _details(said).endswith(f" subs_left_out={rig.share.srt.name}"), _details(said)


@pytest.mark.parametrize("job", ["item-v1", "item-v2", "add-v2"])
def test_a_subtitle_ffmpeg_fails_once_on_is_taken(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _converts(monkeypatch, _once())
    rig.run()
    _went_well(rig)
    _has_the_subtitle(rig)
    assert "subs_left_out" not in _details(said)


@pytest.mark.parametrize("dies", [(STEP, "before"), (COMPLETE, "after"), (COMPLETE, "before")],
                         ids=["before-the-step", "once-recorded", "before-the-handover"])
@pytest.mark.parametrize("job", PACKAGING)
def test_a_run_ended_after_a_restart_still_names_what_is_left_out(
    job: str, dies: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    _fonts(monkeypatch, probe=lambda: BROKEN)
    rig.catalog.dies = dies
    rig.dies()
    rig.run()
    assert rig.catalog.steps[rig.step] == "done" and rig.catalog.errors == []
    assert _details(said).endswith(" fonts_left_out=unread"), _details(said)


def test_a_subtitle_a_further_version_does_not_take_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A take-in that did not find the file; it is back for the package, which
    takes it from the source record's folder or the original's alone."""
    rig = _rig("takein-v2", tmp_path, monkeypatch)
    said = _said(rig)
    text = rig.share.srt.read_text()
    rig.share.srt.unlink()
    rig.run()
    assert _details(said).endswith(f" subs_missing={rig.share.srt.name}")
    rig.share.srt.write_text(text)
    rig.takein, rig.step = False, "package"
    shutil.rmtree(rig.inbox, ignore_errors=True)
    rig.catalog.steps = {"takein": "done", "transcode": "not_applicable", "package": "pending"}
    rig.broker.messages.append(Message(rig.event(step="transcode"), 1))
    rig.run()
    assert rig.catalog.errors == [] and _package(rig)[1]["subtitles"] == []
    assert f"subs_left_out={rig.share.srt.name}" in _details(said), _details(said)


# ----------------------------------------------------------- embedded tracks

def _tracks(mp: pytest.MonkeyPatch, fails: Callable[[list[int]], str | None]) -> list[list[int]]:
    """ffmpeg that writes every output it is given, or fails with what `fails`
    says of the tracks it was asked for. Returns those of each run."""
    runs: list[list[int]] = []

    def run(args, **kwargs):
        asked = [int(args[i + 1].rsplit(":", 1)[1]) for i, a in enumerate(args) if a == "-map"]
        runs.append(asked)
        if (said := fails(asked)) is not None:
            if kwargs.get("check"):
                raise _fails(said)
            return subprocess.CompletedProcess(args, 1, "", said)
        for i, a in enumerate(args):
            if i and args[i - 1] != "-i" and a.endswith((".vtt", ".ass")):
                Path(a).write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello.\n")
        return subprocess.CompletedProcess(args, 0, "", "")

    mp.setattr(subprocess, "run", run)
    return runs


def _with_tracks(*codecs: str) -> pk._Probe:
    return replace(_probe(_stream(None)), subtitles=[
        {"index": i + 1, "codec_type": "subtitle", "codec_name": c} for i, c in enumerate(codecs)])


def _extract(tmp_path: Path, *codecs: str) -> tuple[list[str], list[str]]:
    """The entries and what is left out, of a source with tracks of `codecs`."""
    left_out: list[str] = []
    entries = pk._extract_subtitles(tmp_path / "a.mkv", _with_tracks(*codecs), tmp_path / "subs",
                                    left_out=left_out)
    return [e["id"] for e in entries], left_out


@pytest.mark.parametrize(("codecs", "bad", "taken", "lacks", "runs"), [
    (["subrip"], 0, [], ["sub0"], [[0], [0]]),
    (["subrip", "subrip"], 1, ["sub0"], ["sub1"], [[0, 1], [0], [1]]),
    (["ass"], 0, [], ["sub0"], [[0, 0], [0]]),
    (["hdmv_pgs_subtitle"], 0, [], ["sub0"], [[0], [0]]),
], ids=["one-text", "one-of-two", "styled", "pictures"])
def test_a_track_ffmpeg_cannot_extract_is_tried_twice_and_named(
    codecs: list[str], bad: int, taken: list[str], lacks: list[str], runs: list[list[int]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran = _tracks(monkeypatch, lambda asked: BROKEN if bad in asked else None)
    assert _extract(tmp_path, *codecs) == (taken, lacks)
    assert ran == runs


def test_a_track_ffmpeg_fails_once_on_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fails = _once()
    _tracks(monkeypatch, lambda _asked: fails())
    assert _extract(tmp_path, "subrip") == (["sub0"], [])


def test_a_styled_original_ffmpeg_cannot_copy_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pass writes both, and the script alone fails: the track keeps its WebVTT copy.
    ran: list[int] = []

    def fails(asked: list[int]) -> str | None:
        ran.append(1)
        return BROKEN if len(ran) in (1, 3) else None

    _tracks(monkeypatch, fails)
    assert _extract(tmp_path, "ass") == (["sub0"], ["sub0.ass"])


@pytest.mark.parametrize("codecs", [["subrip"], ["subrip", "subrip"], ["ass"]],
                         ids=["alone", "in-the-pass", "styled"])
def test_a_track_the_storage_fails_is_waited_for(
    codecs: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tracks(monkeypatch, lambda _asked: f"a.mkv: {EIO}")
    with pytest.raises(NotReady, match=EIO):
        pk._extract_subtitles(tmp_path / "a.mkv", _with_tracks(*codecs), tmp_path / "subs")
