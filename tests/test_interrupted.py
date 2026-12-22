"""Three interruptions a run goes on from by itself: a share gone for one call
and back for the next, an add killed while its package moves into the version
folder with the packager started again a day later, and the store's share lost
between the package in its place and the step.

On the rig of test_catalog_away.py: both loops, both layouts."""

from __future__ import annotations

import errno
import json
import os
import shutil
from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
import pytest
from test_catalog_away import ALL, BASE, ITEMS, Message, Rig
from test_library_flow import ITEM, VERSION, Binaries, Share, _Killed

from packager import library, worker
from packager import packager as pk
from packager.katalog import ClaimedItem, KatalogClient

# Every job: the five of ALL, and an add, a package for a version taken in.
JOBS = [*ALL, "add-v2"]


class Disk:
    """The changes a run makes on the disk, counted; `hit` gets the at-th one
    to make, or not. What the stand-in programs write is theirs, not counted:
    a program goes on in the folder it has open."""

    def __init__(self, mp: pytest.MonkeyPatch, at: int = 0,
                 hit: Callable[[Callable[[], object]], object] | None = None) -> None:
        self.n, self.at, self.hit = 0, at, hit
        self.off = self.dead = False
        for owner, name in [(os, n) for n in ("rename", "replace", "unlink", "remove", "rmdir",
                                              "mkdir")] + [(Path, "write_bytes"),
                                                           (Path, "write_text")]:
            mp.setattr(owner, name, self._counted(getattr(owner, name)))
        for name in ("_run_shaka_packager", "_generate_trickplay"):
            mp.setattr(pk, name, self._program(getattr(pk, name)))

    def _counted(self, real):
        def change(*args, **kwargs):
            if self.dead:
                raise _Killed
            if self.off:
                return real(*args, **kwargs)
            self.n += 1
            if self.n != self.at:
                return real(*args, **kwargs)
            self.off = True
            try:
                return self.hit(partial(real, *args, **kwargs))
            finally:
                self.off = False

        return change

    def _program(self, stand_in):
        def run(*args, **kwargs):
            off, self.off = self.off, True
            try:
                return stand_in(*args, **kwargs)
            finally:
                self.off = off

        return run

    def kill(self, _change: Callable[[], object]) -> None:
        self.dead = True
        raise _Killed


def _rig(job: str, tmp_path: Path, mp: pytest.MonkeyPatch) -> Rig:
    add = job == "add-v2"
    rig = Rig("item-v2" if add else job, Share(tmp_path, mp), Binaries(mp), mp)
    pk.PACKAGES_ROOT.mkdir(exist_ok=True)
    if add:
        record = rig.share.record()
        record["library"]["build"].update(mode="takein", originalName="original.mkv")
        library.take_in(ClaimedItem.from_json(record))
        rig.catalog.versions = {VERSION: "taken"}
    return rig


def _went_well(rig: Rig) -> None:
    """Packaged, or taken in, with no failure; every message done; the
    original still there."""
    assert rig.catalog.errors == []
    assert rig.catalog.state == "ready" if rig.extra else rig.catalog.steps[rig.step] == "done"
    assert rig.broker.committed == len(rig.broker.messages)
    assert rig.package_whole()
    assert (rig.x.file.is_file() if rig.extra else rig.share.original.is_file()
            or (rig.share.version_dir / "original.mkv").is_file())


# ------------------------------------------ 1: a share gone for one call

def _away_for_one(rig: Rig, tmp_path: Path, change: Callable[[], object]) -> object:
    """Make one change while the share is away, its empty mount point left."""
    away = tmp_path / "away"
    rig.share.lib.rename(away)
    rig.share.lib.mkdir()
    try:
        return change()
    finally:
        shutil.rmtree(rig.share.lib)
        away.rename(rig.share.lib)


@pytest.mark.parametrize("job", JOBS)
def test_a_share_gone_for_one_change_of_the_disk_fails_no_title(job: str, tmp_path: Path) -> None:
    def run(at: int) -> int:
        folder = tmp_path / str(at)
        with pytest.MonkeyPatch.context() as mp:
            rig = _rig(job, folder, mp)
            rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
            disk = Disk(mp, at, partial(_away_for_one, rig, folder))
            rig.run()
            _went_well(rig)
        shutil.rmtree(folder)
        return disk.n

    for at in range(1, run(0) + 1):
        run(at)


@pytest.mark.parametrize("job", JOBS)
def test_a_file_not_there_for_one_look_is_looked_for_again(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    real = os.path.exists
    looked: list[object] = []

    def exists(path: object) -> bool:
        if os.path.isfile(path) and not looked:       # the file the run is to package
            looked.append(path)
            return False
        return real(path)

    monkeypatch.setattr(os.path, "exists", exists)
    rig.run()
    assert looked and len(rig.broker.stop.waited) == 1
    _went_well(rig)


@pytest.mark.parametrize("job", ITEMS)
def test_a_handoff_not_there_for_one_look_is_looked_for_again(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    looks: list[Path] = []
    if rig.v2:
        real = library.has_handoff

        def has_handoff(inbox: Path) -> bool:
            looks.append(inbox)
            return len(looks) > 2 and real(inbox)    # the record's inbox, then the legacy one

        monkeypatch.setattr(library, "has_handoff", has_handoff)
    else:
        resolve = worker.resolve_inputs

        def once(inbox: Path, original: str):
            looks.append(inbox)
            return resolve(inbox if len(looks) > 1 else tmp_path / "none", original)

        monkeypatch.setattr(worker, "resolve_inputs", once)
    rig.run()
    assert len(rig.broker.stop.waited) == 1
    _went_well(rig)


@pytest.mark.parametrize("job", ALL)
def test_a_file_that_is_really_missing_fails_its_title_at_once(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    source = rig.x.file if rig.extra else rig.share.original
    source.unlink()
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert len(rig.catalog.errors) == 1 and source.name in rig.catalog.errors[0]


def test_a_record_that_lacks_a_file_fails_its_title_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    rig.share.source_dir.mkdir(parents=True)
    (rig.share.source_dir / library.SUMS).write_text("")          # recorded, no source.json
    rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    assert len(rig.catalog.errors) == 1 and "source.json can't be read" in rig.catalog.errors[0]


@pytest.mark.parametrize("job", ITEMS)
def test_a_run_whose_folder_a_second_run_removed_records_no_failure_over_it(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)

    def second(*_args) -> None:
        """A second run of the title, whole, inside the first one's build."""
        if rig.binaries.builds != 1:
            return
        rig.binaries.builds += 1
        client = KatalogClient(BASE, f"{BASE}/token", "worker", "not-a-secret")
        client._http = httpx.Client(transport=httpx.MockTransport(rig.catalog))
        worker._handle_message(ITEM, client, pk.PackageOptions(old_package_grace_seconds=0))

    # The first thing a run writes into its staging folder once it is built.
    owner, name = (library, "note_missing") if rig.v2 else (pk, "_write_atomic")
    real = getattr(owner, name)

    def after_the_second(*args):
        second()
        return real(*args)

    monkeypatch.setattr(owner, name, after_the_second)
    rig.run()
    assert len(rig.broker.stop.waited) == 1
    _went_well(rig)


@pytest.mark.parametrize("job", ALL)
def test_a_run_that_loses_its_share_every_time_fails_its_title_in_the_end(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    lost: list[int] = []

    def fails(*_args, **_kwargs):
        lost.append(1)
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(rig.share.lib))

    if rig.takein:
        monkeypatch.setattr(library, "_source_of", fails)
    else:
        rig.binaries.hooks.append(fails)
    rig.run()
    assert len(lost) == worker.MOMENTS + 1
    assert rig.broker.stop.waited == [worker.CATALOG_PAUSE_SECONDS] * worker.MOMENTS
    assert rig.broker.committed == 1 and len(rig.catalog.errors) == 1
    assert os.strerror(errno.ENOENT) in rig.catalog.errors[0]


# ----------------------------- 2: an add killed while its package moves in

def _killed_at(rig: Rig, mp: pytest.MonkeyPatch, at: int) -> Disk:
    disk = Disk(mp, at)
    disk.hit = disk.kill
    try:
        rig.run()
    except _Killed:
        pass
    return disk


def _a_day_later(rig: Rig) -> None:
    """The packager's start: both its sweeps, everything a day old."""
    pk.sweep_leftovers(0, stale_after_seconds=0)
    library.sweep_staging(rig.share.work, stale_after_seconds=0)


def test_an_add_killed_anywhere_goes_on_after_the_start_a_day_later(tmp_path: Path) -> None:
    def run(at: int) -> int:
        folder = tmp_path / str(at)
        with pytest.MonkeyPatch.context() as mp:
            rig = _rig("add-v2", folder, mp)
            with pytest.MonkeyPatch.context() as changes:
                disk = _killed_at(rig, changes, at)
            if disk.dead:
                _a_day_later(rig)
                rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
                rig.run()
            _went_well(rig)
            assert not rig.share.staging.exists()
        shutil.rmtree(folder)
        return disk.n

    for at in range(1, run(0) + 1):
        run(at)


def _killed_in_the_move(rig: Rig, after: str) -> None:
    """Kill the add once it has renamed `after` into the version folder."""
    real = os.rename

    def rename(src, dst, *args, **kwargs):
        real(src, dst, *args, **kwargs)
        if Path(dst) == rig.share.version_dir / after:
            raise _Killed

    with pytest.MonkeyPatch.context() as hooks:
        hooks.setattr(os, "rename", rename)
        rig.dies()


@pytest.mark.parametrize("sentinel", ["names the version folder", "an older packager's"])
def test_the_sweep_keeps_the_rest_of_a_package_half_added(
    sentinel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    _killed_in_the_move(rig, "hls")
    note = rig.share.staging / pk.SENTINEL
    said = json.loads(note.read_text())
    assert said["versionDir"] == str(rig.share.version_dir)
    if sentinel == "an older packager's":
        del said["versionDir"]
        note.write_text(json.dumps(said))
    _a_day_later(rig)
    assert (rig.share.staging / "version" / library.COMPLETE).is_file()
    rig.run()
    _went_well(rig)
    assert rig.binaries.builds == 1 and not rig.share.staging.exists()


@pytest.mark.parametrize("left", ["nothing moved yet", "the version folder is gone",
                                  "the add is complete"])
def test_the_sweep_takes_a_staging_folder_nothing_needs(
    left: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    after = {"nothing moved yet": "hls", "the version folder is gone": "hls",
             "the add is complete": library.COMPLETE}[left]
    _killed_in_the_move(rig, after)
    if left == "nothing moved yet":
        (rig.share.version_dir / "hls").rename(rig.share.staging / "version" / "hls")
    elif left == "the version folder is gone":
        shutil.rmtree(rig.share.version_dir)
    _a_day_later(rig)
    assert not rig.share.staging.exists()


def test_the_sweep_keeps_what_it_cannot_tell_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    _killed_in_the_move(rig, "hls")
    real = os.listdir

    def listdir(path="."):
        if Path(path) == rig.share.version_dir:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    _a_day_later(rig)
    assert (rig.share.staging / "version" / library.COMPLETE).is_file()


# ------------------------- 3: the store's share lost before the step

def _lost_after_the_record(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Take the share away as soon as the catalog has answered for the
    package; it is back at the third wait."""
    away = tmp_path / "away"

    def lost(real):
        def call(self, *args):
            answer = real(self, *args)
            if not away.exists() and not rig.broker.stop.waited:
                rig.share.lib.rename(away)
                rig.share.lib.mkdir()
            return answer

        return call

    for name in ("packaging_complete", "packaging_complete_v2"):
        monkeypatch.setattr(KatalogClient, name, lost(getattr(KatalogClient, name)))

    def on_wait(waits: int) -> None:
        assert rig.broker.committed == 0 and list(rig.share.lib.iterdir()) == []
        assert rig.catalog.steps.get("package") != "done"
        if waits == 3:
            rig.share.lib.rmdir()
            away.rename(rig.share.lib)

    rig.broker.stop.on_wait = on_wait


@pytest.mark.parametrize("job", ITEMS)
def test_the_share_lost_after_the_record_keeps_the_message_until_the_step_is_done(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    _lost_after_the_record(rig, tmp_path, monkeypatch)
    rig.run()
    assert len(rig.broker.stop.waited) == 3
    rig.ended_well()
    assert rig.catalog.posts == 1


@pytest.mark.parametrize("job", ITEMS)
def test_the_share_lost_after_a_refusal_keeps_the_message_until_the_failure_is_recorded(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    rig.catalog.answers["packaging-complete"] = [httpx.Response(422, json={"error": "no"})]
    _lost_after_the_record(rig, tmp_path, monkeypatch)
    rig.run()
    assert len(rig.broker.stop.waited) == 3 and rig.broker.committed == 1
    assert len(rig.catalog.errors) == 1 and rig.catalog.errors[0].startswith("packaging-complete:")
    assert rig.inbox.is_dir()


@pytest.mark.parametrize("job", ITEMS)
def test_a_handoff_not_there_for_one_look_before_the_step_is_no_new_encode(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    real, answered = library.handoff_id, []

    def handoff_id(inbox: Path) -> str | None:
        if rig.catalog.posts and not answered and inbox == rig.inbox:
            answered.append(inbox)
            return None
        return real(inbox)

    monkeypatch.setattr(library, "handoff_id", handoff_id)
    rig.run()
    assert answered
    rig.ended_well()
