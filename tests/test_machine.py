"""What keeps every title from being packaged fails none of them: a full disk,
a share that is gone or read-only, a missing program, an address no call can
use, a client closed at the stop. And what fails one title still does.

On the rig of test_catalog_away.py: both loops, both layouts."""

from __future__ import annotations

import errno
import os
import shutil
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
import pytest
from test_catalog_away import (
    ALL,
    BASE,
    EXTRAS,
    ITEMS,
    PACKAGES,
    Message,
    Rig,
    _encode_again,
    rigs,
)
from test_library_flow import ITEM, Binaries, Share, _Killed

from packager import library, machine, main, worker
from packager import packager as pk
from packager.katalog import KatalogClient, NoToken, Unavailable

DISK = shutil._ntuple_diskusage


@pytest.fixture
def rig(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(request.param, Share(tmp_path, monkeypatch), Binaries(monkeypatch), monkeypatch)


def _queue(rig: Rig, more: int = 2) -> None:
    for n in range(1, 1 + more):
        rig.broker.messages.append(Message(rig.event(eventId=f"e{n + 1}"), n))


def _built_under(rig: Rig) -> Path:
    if rig.v2:
        return rig.share.work / "staging"
    return rig.share.legacy_inbox.parent


def _breaks(rig: Rig, monkeypatch: pytest.MonkeyPatch, until: int, code: int) -> list[bool]:
    """The folder runs build under takes no file, until that many waits."""
    broken = [True]
    real = machine.tempfile.TemporaryFile

    def temporary(*args, **kwargs):
        if broken[0] and Path(kwargs["dir"]) == _built_under(rig):
            raise OSError(code, os.strerror(code))
        return real(*args, **kwargs)

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0
        assert rig.timeline == []
        broken[0] = waits < until

    monkeypatch.setattr(machine.tempfile, "TemporaryFile", temporary)
    rig.broker.stop.on_wait = on_wait
    return broken


@rigs(PACKAGES)
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EACCES, errno.EROFS, errno.ESTALE, errno.EIO],
                         ids=errno.errorcode.get)
def test_a_share_that_takes_no_file_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    broken = _breaks(rig, monkeypatch, 40, code)

    def fails(_out: Path) -> None:
        if broken[0]:
            raise OSError(code, os.strerror(code))

    rig.binaries.hooks.append(fails)
    logs = rig.run()
    rig.ended_well(builds=2)                             # not tried again while it waited
    said = [e for e in logs if e["event"].endswith(".not_ready")]
    assert len(said) == len(rig.broker.stop.waited) == 40
    assert said[0]["reason"] == f"{os.strerror(code)}: {_built_under(rig)}"


@rigs(ALL)
def test_files_that_are_gone_with_their_share_fail_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Path(rig.record(rig.catalog)["path"])
    away = source.with_name("away")
    source.rename(away)
    if not rig.takein:
        library._remove(rig.inbox)
    rig.catalog.steps["transcode"] = "not_applicable"
    broken = _breaks(rig, monkeypatch, 40, errno.ENOTCONN)
    check = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        check(waits)
        if not broken[0]:
            away.rename(source)

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 40
    assert rig.catalog.errors == [] and rig.catalog.rows == 1 and rig.broker.committed == 1


@rigs(PACKAGES)
def test_an_error_that_escapes_a_run_asks_the_machine_too(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _breaks(rig, monkeypatch, 3, errno.EACCES)
    real = library.handoff_id

    def handoff_id(inbox: Path) -> str | None:
        if broken[0]:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(inbox)

    monkeypatch.setattr(library, "handoff_id", handoff_id)
    rig.run()
    rig.ended_well()
    assert len(rig.broker.stop.waited) == 3


@rigs(PACKAGES)
@pytest.mark.parametrize("free", [1, 11], ids=["full", "room again"])
@pytest.mark.parametrize("how", ["ours", "a program's"])
def test_a_full_disk_waits_and_a_title_too_big_for_it_fails(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, free: int, how: str,
) -> None:
    room = [free]
    monkeypatch.setattr(machine.shutil, "disk_usage",
                        lambda _path: DISK(100 << 30, 0, room[0] << 30))

    def fails(_out: Path) -> None:
        if rig.binaries.builds > 1:
            return
        if how == "ours":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        raise pk.PackageError("ffmpeg failed: av_write_frame(): No space left on device")

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0 and rig.timeline == []
        if waits == 12:
            room[0] = 50

    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = on_wait
    rig.run()
    if free == 1:
        assert len(rig.broker.stop.waited) == 12
        rig.ended_well(builds=2)
    else:
        assert rig.broker.stop.waited == []
        assert rig.timeline == [("package", "failed"), "commit"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_missing_program_fails_no_title(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    there = [False]
    monkeypatch.setattr(machine.shutil, "which", lambda _name: "/bin/x" if there[0] else None)

    def fails(_out: Path) -> None:
        if not there[0]:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", "ffmpeg")

    def on_wait(waits: int) -> None:
        there[0] = waits == 20

    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 20
    rig.ended_well(builds=2)


@rigs(PACKAGES)
@pytest.mark.parametrize("times", [3, 100])
def test_no_memory_is_tried_again_for_five_minutes(rig: Rig, times: int) -> None:
    def fails(_out: Path) -> None:
        if rig.binaries.builds <= times:
            raise MemoryError

    rig.binaries.hooks.append(fails)
    rig.run()
    if times == 3:
        rig.ended_well(builds=4)
    else:
        assert sum(rig.broker.stop.waited) == 300
        assert rig.catalog.errors == ["packager: no memory"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_one_bad_file_fails_its_title(rig: Rig) -> None:
    # The machine writes where it should: the error is this title's.
    def fails(_out: Path) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", "/x/one file.mkv")

    rig.binaries.hooks.append(fails)
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert rig.timeline == [("package", "failed"), "commit"] and rig.inbox.exists()


@rigs(PACKAGES)
def test_a_failure_our_own_fault_keeps_from_being_sent_is_kept(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (rig.inbox / "renditions.json").write_text('{"version": 9}')
    real = KatalogClient._put_step
    calls = []

    def put_step(self, path, status, *args, **ids):
        calls.append(status)
        if status == "failed" and len(calls) < 12:
            raise RuntimeError("broken")
        return real(self, path, status, *args, **ids)

    monkeypatch.setattr(KatalogClient, "_put_step", put_step)
    rig.run()
    assert rig.timeline == [("package", "failed"), "commit"]


# --------------------------------------------------------- how much room is enough

def _too_big(rig: Rig) -> None:
    """The first message's title fills the disk; the next would fit."""
    def fails(_out: Path) -> None:
        if rig.broker.position == 1:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    rig.binaries.hooks.append(fails)


@rigs(PACKAGES)
@pytest.mark.parametrize("small", ["volume", "temporary folder"])
def test_a_small_volume_does_not_hold_the_queue(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, small: str,
) -> None:
    _queue(rig, 1)
    temporary = Path(machine.tempfile.gettempdir())

    def usage(path: Path) -> object:
        if small == "volume" or Path(path) == temporary:
            return DISK(50 << 30, 42 << 30, 8 << 30)
        return DISK(9000 << 30, 8000 << 30, 1000 << 30)

    monkeypatch.setattr(machine.shutil, "disk_usage", usage)
    _too_big(rig)
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 2
    assert len(rig.catalog.errors) == 1


@rigs(PACKAGES)
def test_a_title_that_fills_the_disk_twice_fails(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue(rig, 1)
    room = [1]
    monkeypatch.setattr(machine.shutil, "disk_usage",
                        lambda _path: DISK(1000 << 30, 0, room[0] << 30))

    def fills(_out: Path) -> None:
        room[0] = 1
        if rig.broker.position == 1:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    rig.binaries.hooks.append(fills)
    rig.broker.stop.on_wait = lambda _n: room.__setitem__(0, 50)
    rig.run()
    assert rig.binaries.builds == 3 and len(rig.broker.stop.waited) == 1
    assert len(rig.catalog.errors) == 1 and rig.catalog.errors[0].startswith("packager: No space")
    assert rig.broker.committed == 2


# --------------------------------------------------------------- what is asked

@rigs(PACKAGES)
@pytest.mark.parametrize("how", ["takes no file", "none found"])
def test_a_temporary_folder_that_takes_no_file_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    broken = [True]
    temporary, real = Path(machine.tempfile.gettempdir()), machine.tempfile.TemporaryFile

    def temporary_file(*args, **kwargs):
        if broken[0] and Path(kwargs["dir"]) == temporary:
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        return real(*args, **kwargs)

    def gettempdir() -> str:
        if broken[0]:
            raise FileNotFoundError(errno.ENOENT, "No usable temporary directory found")
        return str(temporary)

    if how == "none found":
        monkeypatch.setattr(machine.tempfile, "gettempdir", gettempdir)
    else:
        monkeypatch.setattr(machine.tempfile, "TemporaryFile", temporary_file)

    def fails(_out: Path) -> None:
        if broken[0]:
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))

    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = lambda n: broken.__setitem__(0, n < 10)
    rig.run()
    assert len(rig.broker.stop.waited) == 10
    # Without a temporary folder a run ends before it builds.
    rig.ended_well(builds=1 if how == "none found" else 2)


@rigs(PACKAGES)
def test_a_share_that_says_it_is_full_only_when_flushed_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = [True]
    real = os.fsync

    def fsync(fd: int) -> None:
        if broken[0]:
            raise OSError(errno.EDQUOT, os.strerror(errno.EDQUOT))
        real(fd)

    def fails(_out: Path) -> None:
        if broken[0]:
            raise OSError(errno.EDQUOT, os.strerror(errno.EDQUOT))

    monkeypatch.setattr(machine.os, "fsync", fsync)
    rig.binaries.hooks.append(fails)
    rig.broker.stop.on_wait = lambda n: broken.__setitem__(0, n < 10)
    rig.run()
    assert len(rig.broker.stop.waited) == 10
    rig.ended_well(builds=2)


@rigs(ITEMS)
def test_an_empty_mount_point_is_not_the_share(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Were the start to name the package store, it would be this one.
    monkeypatch.setattr(main, "PACKAGES_ROOT", pk.PACKAGES_ROOT, raising=False)
    rig.record(rig.catalog)
    away = tmp_path / "away"
    rig.share.lib.rename(away)
    rig.share.lib.mkdir()

    def on_wait(waits: int) -> None:
        assert list(rig.share.lib.iterdir()) == [] and rig.broker.committed == 0
        if waits == 5:
            rig.share.lib.rmdir()
            away.rename(rig.share.lib)

    rig.broker.stop.on_wait = on_wait
    main._sweep(600.0, str(rig.share.work))              # what a start does there
    assert list(rig.share.lib.iterdir()) == []
    logs = rig.run()
    assert len(rig.broker.stop.waited) == 5
    rig.ended_well()
    said = {e["reason"] for e in logs if e["event"] == "packager.not_ready"}
    under = _built_under(rig)
    assert said == {f"folder missing: {under} (check the mount: {under.parent} is empty or "
                    f"not there)"}


# ------------------------------------------- what a run may make on the share

def _source_elsewhere(rig: Rig, tmp_path: Path) -> None:
    """The title's files on another volume than the package store, and no
    handoff on the store."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    record = rig._record
    record["path"] = str(shutil.copy(record["path"], elsewhere))
    for sidecar in record.get("subtitleFiles", []):
        sidecar["path"] = str(shutil.copy(sidecar["path"], elsewhere))
    library._remove(rig.share.lib / "packages")
    rig.catalog.steps["transcode"] = "not_applicable"


def _share_goes(rig: Rig, tmp_path: Path) -> Callable[[], None]:
    """Take the share away when asked, once, leaving its empty mount point; it
    is back at the third wait."""
    away = tmp_path / "away"
    gone: list[bool] = []

    def goes() -> None:
        if not gone:
            gone.append(True)
            rig.share.lib.rename(away)
            rig.share.lib.mkdir()

    def on_wait(waits: int) -> None:
        # Nothing in the bare mount point, and nothing recorded.
        assert list(rig.share.lib.iterdir()) == []
        assert rig.broker.committed == 0 and rig.catalog.rows == 0
        assert rig.catalog.steps.get(rig.step) != "done" and rig.catalog.errors == []
        if waits == 3:
            rig.share.lib.rmdir()
            away.rename(rig.share.lib)

    rig.broker.stop.on_wait = on_wait
    return goes


def _packaged_after_three_waits(rig: Rig) -> None:
    assert len(rig.broker.stop.waited) == 3
    assert rig.package_whole() and rig.catalog.rows == 1 and rig.broker.committed == 1
    assert rig.catalog.steps[rig.step] == "done" and rig.catalog.errors == []


@rigs(ALL)
def test_a_share_that_goes_away_once_the_run_began_gets_no_folder(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The package store's title has its files elsewhere: they would build.
    if not rig.v2:
        _source_elsewhere(rig, tmp_path)
    goes = _share_goes(rig, tmp_path)
    real = KatalogClient._put_step

    def put_step(self, path, status, *args, **ids):
        answer = real(self, path, status, *args, **ids)
        if status == "in_progress":
            goes()
        return answer

    monkeypatch.setattr(KatalogClient, "_put_step", put_step)
    rig.run()
    _packaged_after_three_waits(rig)


@rigs(ITEMS)
def test_a_share_that_goes_away_during_the_build_gets_no_folder(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not rig.v2:
        _source_elsewhere(rig, tmp_path)
    goes = _share_goes(rig, tmp_path)
    real = pk._prepare_source

    def prepare(*args, **kwargs):
        goes()                       # the subtitles' folder is made after this
        return real(*args, **kwargs)

    monkeypatch.setattr(pk, "_prepare_source", prepare)
    rig.run()
    _packaged_after_three_waits(rig)


@rigs(["item-v1", "extra-v1"])
def test_a_new_volume_that_holds_the_titles_files_needs_no_folder_made(rig: Rig) -> None:
    library._remove(rig.share.lib / "packages")              # no store, no handoff
    rig.catalog.steps["transcode"] = "not_applicable"
    rig.run()
    assert rig.broker.stop.waited == [] and rig.package_whole()
    assert rig.catalog.steps[rig.step] == "done" and rig.catalog.errors == []


@pytest.mark.parametrize("above", ["empty", "not there"])
def test_no_folder_is_made_in_a_bare_mount_point(tmp_path: Path, above: str) -> None:
    mount = tmp_path / "katalog"
    if above == "empty":
        mount.mkdir()
    with pytest.raises(machine.FolderMissing):
        machine.make_folder(mount / "packages")
    assert [p.name for p in tmp_path.rglob("*")] == (["katalog"] if above == "empty" else [])
    mount.mkdir(exist_ok=True)
    (mount / "movies").mkdir()                               # the volume holds something
    machine.make_folder(mount / "packages")
    assert (mount / "packages").is_dir()


def test_the_levels_below_a_folder_never_bring_it_back(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        machine.make_below(tmp_path / "gone", tmp_path / "gone" / "movies" / "f0")
    assert list(tmp_path.iterdir()) == []
    machine.make_below(tmp_path, tmp_path / "movies" / "f0")
    machine.make_below(tmp_path, tmp_path / "movies" / "f0")          # there already
    assert (tmp_path / "movies" / "f0").is_dir()


_WITH_A_SUBTITLE = pk._Probe(
    container="matroska,webm", duration_ms=600_000, video={"index": 0}, audio=[],
    subtitles=[{"index": 1, "codec_name": "subrip"}], video_index=0)


@pytest.mark.parametrize("writes", [
    lambda stage: pk._extract_subtitles(Path("/m/src.mkv"), _WITH_A_SUBTITLE, stage / "subs"),
    lambda stage: pk._convert_subtitle_files([None], stage / "subs", stage, first=0),
    lambda stage: pk._generate_trickplay(Path("/m/src.mkv"), _WITH_A_SUBTITLE, stage / "trickplay"),
    lambda stage: pk._run_shaka_packager(Path("/m/v0.mp4"), [], [], [], stage),
], ids=["subtitles", "subtitle files", "trickplay", "hls"])
def test_a_staging_folder_that_is_gone_is_not_made_again(
    tmp_path: Path, writes: Callable[[Path], object],
) -> None:
    with pytest.raises(FileNotFoundError):
        writes(tmp_path / "gone" / ".staging")
    assert list(tmp_path.iterdir()) == []


@rigs(ITEMS)
def test_a_new_volume_waits_until_its_folder_is_made(rig: Rig, tmp_path: Path) -> None:
    rig.record(rig.catalog)
    rig.share.lib.rename(tmp_path / "away")
    rig.share.lib.mkdir()

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0
        if waits == 3:
            _built_under(rig).mkdir(parents=True)

    rig.broker.stop.on_wait = on_wait
    rig.run()
    # The title's files are still not there: that is its own fault now.
    assert len(rig.broker.stop.waited) == 3 and rig.broker.committed == 1
    assert len(rig.catalog.errors) == 1


@rigs(PACKAGES)
@pytest.mark.parametrize("what", ["gone", "unusable"])
def test_a_handoff_on_a_share_that_is_gone_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, what: str,
) -> None:
    there = rig.inbox if what == "gone" else rig.inbox / "renditions.json"
    away = tmp_path / "away"
    if rig.extra and what == "gone":           # its own file is packaged then
        library._remove(rig.inbox)
        there = Path(rig._record["path"])
    there.rename(away)
    if what == "unusable":
        there.write_text('{"version": 9}')
    broken = _breaks(rig, monkeypatch, 40, errno.ENOTCONN)
    check = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        check(waits)
        if not broken[0]:
            away.rename(there)

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 40
    assert rig.catalog.errors == [] and rig.catalog.rows == 1 and rig.broker.committed == 1


@rigs(["item-v2", "takein-v2"])
def test_an_original_a_gone_share_keeps_in_staging_fails_no_title(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = _breaks(rig, monkeypatch, 4, errno.EROFS)
    real = library.restore_original
    monkeypatch.setattr(library, "restore_original",
                        lambda staging: not broken[0] and real(staging))
    rig.run()
    assert len(rig.broker.stop.waited) == 4
    rig.ended_well()


# ----------------------------------------------------- the step of one that waits

def _full(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The first run fills the disk; the GiB that are free from then on."""
    room = [1]
    monkeypatch.setattr(machine.shutil, "disk_usage",
                        lambda _path: DISK(1000 << 30, 0, room[0] << 30))

    def fails(_out: Path) -> None:
        if rig.binaries.builds == 1:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    rig.binaries.hooks.append(fails)
    return room


@rigs(PACKAGES)
def test_a_step_that_waits_is_reported_every_ten_minutes(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    room = _full(rig, monkeypatch)
    rig.broker.stop.on_wait = lambda n: room.__setitem__(0, 50 if n == 90 else 1)
    rig.run()
    rig.ended_well(builds=2)
    # The last is asked once more, before what was built is put in place.
    assert rig.catalog.heard == [0, 30, 630, 1230, 1830, 2430, 2700, 2700]


@rigs(PACKAGES)
def test_a_wait_of_seven_hours_is_never_two_hours_silent(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Past that the catalog sends the event again, and a second worker
    # builds the title beside this one.
    monkeypatch.setattr(worker, "CATALOG_PAUSE_SECONDS", 300.0)
    room = _full(rig, monkeypatch)

    def on_wait(waits: int) -> None:
        assert rig.broker.stop.seconds - rig.catalog.heard[-1] < 3600
        room[0] = 50 if waits == 84 else 1

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert rig.broker.stop.seconds == 7 * 3600
    rig.ended_well(builds=2)


def _set(rig: Rig, word: str) -> None:
    if rig.extra:
        rig.catalog.state = word
    else:
        rig.catalog.steps["package"] = word


@rigs(PACKAGES)
@pytest.mark.parametrize("how", ["failed", "pending", "finished", "gone", "silent"])
def test_a_wait_ends_when_the_step_is_no_longer_its_runs(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    room = _full(rig, monkeypatch)

    def on_wait(waits: int) -> None:
        if waits != 5:
            return
        if how in ("failed", "pending"):
            _set(rig, how)
        elif how == "finished":
            _set(rig, "ready" if rig.extra else "done")
        elif how == "gone":
            rig.catalog.always["record" if rig.extra else "steps"] = 404
        else:                         # another title's run took three hours
            rig.broker.stop.seconds += 3 * 3600
            room[0] = 50

    rig.broker.stop.on_wait = on_wait
    logs = rig.run()
    assert rig.binaries.builds == 1 and rig.broker.committed == 1
    assert rig.catalog.errors == [] and rig.timeline == ["commit"] and rig.inbox.exists()
    assert len(rig.broker.stop.waited) == (5 if how == "silent" else 21)
    assert [e["event"].rsplit(".", 1)[1] for e in logs][-2:-1] == ["wait_over"]


CALLS = ("steps", "record", "heartbeat")


@rigs(PACKAGES)
@pytest.mark.parametrize("calls", [CALLS, ("heartbeat",)], ids=["catalog", "reports"])
@pytest.mark.parametrize("first", [15, 20])
def test_a_catalog_that_restarts_while_a_title_waits_ends_no_wait(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, first: int, calls: tuple[str, ...],
) -> None:
    room = _full(rig, monkeypatch)

    def on_wait(waits: int) -> None:
        for call in calls:
            if first <= waits < first + 4:                # two minutes
                rig.catalog.always[call] = 503
            else:
                rig.catalog.always.pop(call, None)
        room[0] = 50 if waits == first + 14 else 1

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == first + 14
    rig.ended_well(builds=2)


@rigs(PACKAGES)
@pytest.mark.parametrize("calls", [CALLS, ("heartbeat",)], ids=["catalog", "reports"])
def test_a_running_step_is_given_up_after_an_hour_without_a_report(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, calls: tuple[str, ...],
) -> None:
    monkeypatch.setattr(worker, "CATALOG_PAUSE_SECONDS", 60.0)
    _full(rig, monkeypatch)

    def on_wait(waits: int) -> None:
        if waits == 5:
            rig.catalog.always.update(dict.fromkeys(calls, 503))

    rig.broker.stop.on_wait = on_wait
    logs = rig.run()
    # Its last report was taken after the first pause.
    assert rig.catalog.heard == [0, 60] and rig.broker.stop.seconds == 60 + 3600
    assert rig.broker.committed == 1 and rig.timeline == ["commit"] and rig.inbox.exists()
    assert [e["reason"] for e in logs if e["event"].endswith("wait_over")] == ["no report taken"]


def test_no_title_of_ten_partitions_is_given_up_for_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One consumer has them all: each waits for the others' pauses too."""
    now, committed, built = [0.0], [], []

    class Stopped(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            now[0] += timeout or 0.0
            return False

    class Partition(Message):
        def partition(self) -> int:
            return self.offset()

    class Consumer:
        def seek(self, _to: object) -> None:
            pass

        def commit(self, message: Message) -> None:
            committed.append(message.partition())

    def full() -> str | None:
        return "full" if now[0] < 7200 else None

    def work(n: int) -> None:
        if full():
            raise machine.NotReady("full", full, full=True)
        built.append(n)

    def alive(_first: bool) -> tuple[str, bool]:
        if 1800 <= now[0] < 1920:
            raise Unavailable("http 503")
        return "in_progress", True

    monkeypatch.setattr(worker, "clock", lambda: now[0])
    messages = worker.Messages(Consumer(), Stopped(), "packager")
    waiting = [Partition({}, n) for n in range(10)]
    while waiting and now[0] < 9000:
        for message in list(waiting):
            n = message.partition()
            messages.handle(message, partial(work, n), lambda _reason, **_kw: None, alive)
            if n in committed:
                waiting.remove(message)
    assert sorted(built) == sorted(committed) == list(range(10))


def _before_its_start(rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[bool]:
    """A retry whose files are on a share that is gone for 3 h 20 min: it
    waits before it has said that it runs."""
    monkeypatch.setattr(worker, "CATALOG_PAUSE_SECONDS", 300.0)
    rig.broker.messages[0] = Message(rig.event(status="retry"), 0)
    there = Path(rig._record["path"]) if rig.extra else rig.inbox
    if rig.extra:                                         # packaged as it is then
        library._remove(rig.inbox)
    there.rename(tmp_path / "away")
    broken = _breaks(rig, monkeypatch, 40, errno.ENOTCONN)
    check = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        check(waits)
        if not broken[0]:
            (tmp_path / "away").rename(there)

    rig.broker.stop.on_wait = on_wait
    return broken


@rigs(PACKAGES)
def test_a_retry_that_waits_before_its_run_begins_is_said_to_run(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # The catalog fails a retry it sent and no worker started within two
    # hours: the last attempt would be over, with nobody to package the title.
    _before_its_start(rig, monkeypatch, tmp_path)
    check = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        check(waits)
        if waits > 1:
            word = rig.catalog.state if rig.extra else rig.catalog.steps["package"]
            assert word in worker.RUNS
            assert rig.broker.stop.seconds - rig.catalog.heard[-1] < 3600

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert len(rig.broker.stop.waited) == 40 and rig.binaries.builds == 1
    assert rig.catalog.errors == [] and rig.catalog.rows == 1 and rig.broker.committed == 1


@rigs(ITEMS)
def test_a_retry_that_waits_before_its_run_begins_is_not_sent_again(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Sent again, it would be built by a second worker beside this one.
    _before_its_start(rig, monkeypatch, tmp_path)
    check, sent = rig.broker.stop.on_wait, [False]

    def on_wait(waits: int) -> None:
        check(waits)
        if rig.broker.stop.seconds >= 7200 and rig.catalog.steps["package"] == "pending":
            sent[0] = True

    def second(_out: Path) -> None:
        if sent[0] and rig.binaries.builds == 1:
            client = KatalogClient(BASE, f"{BASE}/token", "worker", "not-a-secret")
            client._http = httpx.Client(transport=httpx.MockTransport(rig.catalog))
            worker._handle_message(ITEM, client, pk.PackageOptions(), retry=True)

    rig.binaries.hooks.append(second)
    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert not sent[0]
    rig.ended_well()


@rigs(PACKAGES)
def test_a_step_the_catalog_never_heard_of_is_not_given_up(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # No report is taken for three hours, and the step still waits for its
    # worker. Acked then, a first event would be retried by nobody.
    _before_its_start(rig, monkeypatch, tmp_path)
    check = rig.broker.stop.on_wait
    rig.catalog.always["heartbeat"] = 503

    def on_wait(waits: int) -> None:
        check(waits)
        if waits == 36:
            del rig.catalog.always["heartbeat"]

    rig.broker.stop.on_wait = on_wait
    logs = rig.run()
    assert len(rig.broker.stop.waited) == 36 and rig.broker.committed == 1
    # It is given up only once it is said to run, which the catalog retries.
    assert (rig.catalog.state if rig.extra else rig.catalog.steps["package"]) in worker.RUNS
    over = [e["reason"] for e in logs if e["event"].endswith("wait_over")]
    assert over == ["silent for too long"]


@rigs(EXTRAS)
@pytest.mark.parametrize("state", ["pending", "queued", "transcoding"])
def test_an_extra_encoded_again_while_it_waits_is_packaged_from_the_new_encode(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    room = _full(rig, monkeypatch)

    def on_wait(waits: int) -> None:
        if waits == 5:
            rig.catalog.state = state
            library._remove(rig.inbox)            # the transcoder clears it first
            room[0] = 50

    rig.broker.stop.on_wait = on_wait
    rig.run()
    assert rig.binaries.builds == 1 and rig.broker.committed == 1 and rig.catalog.errors == []
    _encode_again(rig)
    rig.catalog.state = "transcoded"
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.run()
    assert rig.binaries.builds == 2 and rig.catalog.state == "ready" and rig.broker.committed == 2


# ------------------------------------------------------------------- the client

@pytest.mark.parametrize("url", ["http://catalog.test\n", "http://catalog.test:80x"])
def test_an_address_no_call_can_use_stops_the_start(url: str) -> None:
    for base, token in ((url, "http://a.test/token"), ("http://a.test", url)):
        with pytest.raises(httpx.InvalidURL):
            KatalogClient(base, token, "w", "x")


@pytest.mark.parametrize("token", [None, "t"], ids=["token", "call"])
def test_a_closed_client_is_an_outage(token: str | None) -> None:
    client = KatalogClient("http://a.test", "http://a.test/token", "w", "x")
    client._token, client._token_expires_at = token, 1e12
    client.close()
    with pytest.raises(NoToken):
        client._request("GET", "/x")
    with pytest.raises(Unavailable) as away:
        client.get_steps("x")
    assert away.value.limited is False


@rigs(PACKAGES)
def test_a_client_closed_at_the_stop_commits_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _queue(rig)
    real = KatalogClient._hand_over

    def hand_over(self, *args, **ids):
        self.close()
        rig.broker.stop.set()
        return real(self, *args, **ids)

    monkeypatch.setattr(KatalogClient, "_hand_over", hand_over)
    rig.run()
    assert rig.broker.committed == 0 and rig.timeline == [] and rig.inbox.exists()


# ------------------------------------------------- a crash in each of the deletes

@rigs(["item-v2"])
@pytest.mark.parametrize("handoff", ["encoded", "none"])
@pytest.mark.parametrize("at", ["first file", "last file", "folder", "sentinel", "staging"])
def test_a_crash_in_the_deletes_leaves_no_handoff_behind(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, handoff: str, at: str,
) -> None:
    if handoff == "none":
        library._remove(rig.inbox)
        rig.catalog.steps["transcode"] = "not_applicable"
    names = {"last file": rig.inbox / "renditions.json", "folder": rig.inbox}
    real_remove, real_unlink, cleared = library._remove, Path.unlink, library._cleared

    def remove(path: Path) -> bool:
        if path == names.get(at):
            raise _Killed
        gone = real_remove(path)
        if at == "first file" and path.parent == rig.inbox:
            raise _Killed
        return gone

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if at == "sentinel" and self == rig.share.staging / pk.SENTINEL:
            raise _Killed
        real_unlink(self, missing_ok=missing_ok)

    def clears(staging: Path) -> bool:
        if at == "staging":
            raise _Killed
        return cleared(staging)

    with monkeypatch.context() as m:
        m.setattr(library, "_remove", remove)
        m.setattr(library, "_cleared", clears)
        m.setattr(Path, "unlink", unlink)
        if handoff == "none" and at in ("first file", "last file", "folder"):
            rig.run()                                    # nothing of the kind to delete
        else:
            rig.dies()
    rig.run()
    assert rig.catalog.rows == 1 and rig.catalog.posts == 1 and rig.binaries.builds == 1
    assert rig.catalog.steps["package"] == "done" and rig.broker.committed == 1
    if at != "folder":                                   # an empty one, for the transcoder
        assert not rig.inbox.exists()
    else:
        assert not rig.inbox.exists() or list(rig.inbox.iterdir()) == []
    # Asked for again, it is packaged again, or says what it needs.
    rig.catalog.steps["package"] = "pending"
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.run()
    if handoff == "none":
        assert rig.binaries.builds == 2 and rig.catalog.steps["package"] == "done"
    else:
        assert rig.catalog.steps["package"] == "failed"
        assert "transcode the item again" in rig.catalog.errors[0]


@rigs(["item-v1", "extra-v1", "extra-v2"])
@pytest.mark.parametrize("prepared", [False, True])
def test_a_crash_in_the_delete_of_a_handoff_no_sentinel_names_leaves_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, prepared: bool,
) -> None:
    # Nothing ends that delete, so what is left must not pass for a handoff.
    if prepared:
        (rig.inbox / "prepared.mkv").write_bytes(b"x")
    real = library._remove
    gone: list[str] = []

    def remove(path: Path) -> bool:
        if path == rig.inbox:
            raise _Killed
        gone.append(path.name)
        return real(path)

    with monkeypatch.context() as m:
        m.setattr(library, "_remove", remove)
        rig.dies()
    assert gone == ["prepared.mkv"] * prepared + ["renditions.json"]
    assert (rig.inbox / "v1.mkv").exists() and library.handoff_id(rig.inbox) is None


@rigs(["item-v2"])
def test_a_handoff_that_loses_a_rendition_is_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = library._remove

    def remove(path: Path) -> bool:
        return path.name != "v1.mkv" and path != rig.inbox and real(path)

    (rig.inbox / "v1.mkv").write_bytes(b"x")
    monkeypatch.setattr(library, "_remove", remove)
    rig.run()
    assert rig.catalog.steps["package"] == "done"
    assert [p.name for p in rig.inbox.iterdir()] == ["v1.mkv"]
    assert library.handoff_id(rig.inbox) is None


# ------------------------------------------------- when the settings are read

@rigs(PACKAGES)
def test_a_step_that_waits_for_the_settings_does_not_say_it_runs(rig: Rig) -> None:
    said: list[str] = []
    rig.catalog.answers["settings"] = [503] * 3
    rig.broker.stop.on_wait = lambda _n: said.append(rig.catalog.steps["package"])
    rig.run()
    assert said == ["pending"] * 3
    rig.ended_well()
