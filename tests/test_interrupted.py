"""Three interruptions a run goes on from by itself: a share gone for one call
and back for the next, an add killed while its package moves into the version
folder with the packager started again a day later, and the store's share lost
between the package in its place and the step.

On the rig of test_catalog_away.py: both loops, both layouts."""

from __future__ import annotations

import builtins
import errno
import fcntl
import io
import json
import os
import shutil
import threading
from collections.abc import Callable
from functools import partial
from itertools import pairwise
from pathlib import Path

import httpx
import pytest
from structlog.testing import capture_logs
from test_catalog_away import ALL, BASE, EXTRA, ITEMS, PACKAGES, Message, Rig
from test_library_flow import ITEM, VERSION, Binaries, Share, _handoff, _Killed

from packager import library, machine, worker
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


@pytest.mark.parametrize("unseen", ["by the run's inputs", "from the start on"])
@pytest.mark.parametrize("job", ITEMS)
def test_a_handoff_not_there_for_one_look_is_looked_for_again(
    job: str, unseen: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    looks: list[Path] = []
    if unseen == "from the start on":       # the share away for longer than one look
        identify, missed = library.handoff_id, []

        def handoff_id(inbox: Path) -> str | None:
            if inbox == rig.inbox and not missed:
                missed.append(inbox)
                return None
            return identify(inbox)

        monkeypatch.setattr(library, "handoff_id", handoff_id)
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


@pytest.mark.parametrize("unread", ["the version folder", "the staged .complete"])
def test_the_sweep_keeps_what_it_cannot_tell_about(
    unread: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    _killed_in_the_move(rig, "hls")
    name, target = ("listdir", rig.share.version_dir) if unread == "the version folder" \
        else ("stat", rig.share.staging / "version" / library.COMPLETE)
    real = getattr(os, name)

    def fails(path=".", **kwargs):
        if isinstance(path, str | os.PathLike) and Path(path) == target:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(path, **kwargs)

    with monkeypatch.context() as hooks:
        hooks.setattr(os, name, fails)
        _a_day_later(rig)
    assert (rig.share.staging / "version" / library.COMPLETE).is_file()


# ------------------------- 3: the store's share lost before the step

def _lost_after_the_record(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, back_at: int = 3,
) -> None:
    """Take the share away as soon as the catalog has answered for the
    package; it is back at the `back_at`-th wait."""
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
        if waits == back_at:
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


@pytest.mark.parametrize("job", ITEMS)
def test_the_wait_before_the_step_is_reported_like_any_other(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    waits = int(2.5 * worker.REPORT_SECONDS / worker.CATALOG_PAUSE_SECONDS)
    _lost_after_the_record(rig, tmp_path, monkeypatch, back_at=waits)
    rig.run()
    assert len(rig.broker.stop.waited) == waits
    said = [at for at in rig.catalog.heard if at]        # but for the run's own start
    gaps = [later - sooner for sooner, later in pairwise(said)]
    assert len(gaps) == 2
    assert all(0 <= gap - worker.REPORT_SECONDS <= worker.CATALOG_PAUSE_SECONDS for gap in gaps)
    rig.ended_well()
    assert rig.catalog.posts == 1


# ------------------------------------------ one look at the share that fails

def _fails(number: int, path: object) -> OSError:
    return OSError(number, os.strerror(number), str(path))


class Looks:
    """The looks a run takes at the parts of an add and the folders they lie in,
    counted; the at-th fails with `number` (ENOENT: an empty mount point where
    the share was)."""

    def __init__(self, mp: pytest.MonkeyPatch, rig: Rig, at: int, number: int) -> None:
        self.n, self.at, self.number = 0, at, number
        self.folders = (rig.share.staging, rig.share.staging / "version", rig.share.version_dir)
        for name in ("stat", "lstat", "scandir", "listdir"):
            mp.setattr(os, name, self._counted(getattr(os, name)))
        real = io.open

        def opened(path, mode="r", *args, **kwargs):
            if "r" in mode:
                self._look(path)
            return real(path, mode, *args, **kwargs)

        mp.setattr(io, "open", opened)
        mp.setattr(builtins, "open", opened)

    def _look(self, path: object) -> None:
        if isinstance(path, str | os.PathLike) \
                and (Path(path) in self.folders or Path(path).parent in self.folders):
            self.n += 1
            if self.n == self.at:
                raise _fails(self.number, path)

    def _counted(self, real):
        def look(path=".", *args, **kwargs):
            self._look(path)
            return real(path, *args, **kwargs)

        return look


@pytest.mark.parametrize("number", [errno.ENOENT, errno.ESTALE, errno.EIO],
                         ids=["gone", "stale", "io"])
@pytest.mark.parametrize("met_by", ["the start a day later", "the run"])
def test_one_look_that_fails_loses_nothing_of_a_package_half_added(
    met_by: str, number: int, tmp_path: Path,
) -> None:
    def run(at: int) -> int:
        folder = tmp_path / str(at)
        with pytest.MonkeyPatch.context() as mp:
            rig = _rig("add-v2", folder, mp)
            _killed_in_the_move(rig, "hls")
            with pytest.MonkeyPatch.context() as hooks:
                looks = Looks(hooks, rig, at, number)
                if met_by == "the run":
                    rig.run()
                else:
                    _a_day_later(rig)
            # Whatever that look met, the rest is there for the next try.
            _a_day_later(rig)
            rig.catalog.errors.clear()
            rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
            rig.run()
            assert rig.catalog.errors == [] and rig.package_whole(), at
            assert rig.binaries.builds == 1, at           # completed, not built again
        shutil.rmtree(folder)
        return looks.n

    for at in range(1, run(0) + 1):
        run(at)


def test_an_add_that_fails_keeps_its_rest_where_the_version_folder_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    rename, listdir, broken = os.rename, os.listdir, []

    def renames(src, dst, *args, **kwargs):
        """The move fails at the chain, and so does moving it back."""
        if Path(dst) == rig.share.version_dir / library.SUMS \
                or (broken and Path(src).is_relative_to(rig.share.version_dir)):
            broken.append(dst)
            raise _fails(errno.EIO, dst)
        return rename(src, dst, *args, **kwargs)

    def lists(path="."):
        if broken and Path(path) == rig.share.version_dir:
            raise _fails(errno.EIO, path)
        return listdir(path)

    with monkeypatch.context() as hooks:
        hooks.setattr(os, "rename", renames)
        hooks.setattr(os, "listdir", lists)
        rig.run()
    assert len(broken) > 1 and len(rig.catalog.errors) == 1
    assert (rig.share.staging / "version" / library.COMPLETE).is_file()
    rig.catalog.errors.clear()
    rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
    rig.run()
    assert rig.catalog.errors == [] and rig.package_whole() and rig.binaries.builds == 1


def test_a_listing_of_the_staged_rest_that_misses_once_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    _killed_in_the_move(rig, "hls")
    real, missed = os.listdir, []

    def listdir(path="."):
        if Path(path) == rig.share.staging / "version" and not missed:
            missed.append(path)
            raise _fails(errno.ENOENT, path)
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    rig.run()
    assert missed and len(rig.broker.stop.waited) == 1
    _went_well(rig)
    assert rig.binaries.builds == 1


@pytest.mark.parametrize("said", [None, "", 1, {}], ids=["null", "empty", "number", "object"])
def test_a_version_folder_that_is_no_path_stops_no_sweep(
    said: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("add-v2", tmp_path, monkeypatch)
    _killed_in_the_move(rig, "hls")
    note = rig.share.staging / pk.SENTINEL
    note.write_text(json.dumps({**json.loads(note.read_text()), "versionDir": said}))
    other = rig.share.staging.parent / "a-dead-run"
    other.mkdir()
    with capture_logs() as logs:
        _a_day_later(rig)
    assert (rig.share.staging / "version" / library.COMPLETE).is_file() and not other.exists()
    assert [line["dir"] for line in logs if line["event"] == "packager.sweep.half_added"] \
        == [str(rig.share.staging)]


@pytest.mark.parametrize("job", PACKAGES)
def test_one_missed_look_at_the_handoff_at_the_start_is_no_new_encode(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    real, missed = Path.stat, []

    def stat(path: Path, **kwargs):
        if path == rig.inbox / "renditions.json" and not missed:
            missed.append(path)
            raise _fails(errno.ENOENT, path)
        return real(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    rig.run()
    assert missed and rig.broker.stop.waited == []
    rig.ended_well()


def _rungs(rig: Rig) -> int:
    if rig.extra:
        root = rig.x.extra_dir if rig.v2 else pk._item_root(EXTRA, "extra")
    else:
        root = rig.share.version_dir if rig.v2 else pk._item_root(ITEM, "movie")
    listed = json.loads((root / ("package.json" if rig.v2 else "manifest.json")).read_text())
    return len(listed["renditions"]["video"])


@pytest.mark.parametrize("beside", ["the list alone", "an older prepared.mkv beside it"])
@pytest.mark.parametrize("job", PACKAGES)
def test_a_list_that_was_seen_and_is_then_not_there_is_waited_for(
    job: str, beside: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    if beside != "the list alone":
        (rig.inbox / "prepared.mkv").write_bytes(b"x")
    real, missed = Path.exists, []

    def exists(path: Path) -> bool:
        if path == rig.inbox / "renditions.json" and not missed:
            missed.append(path)
            return False
        return real(path)

    monkeypatch.setattr(Path, "exists", exists)
    rig.run()
    assert missed and len(rig.broker.stop.waited) == 1
    assert _rungs(rig) == 2          # by the list: not the original, not another file
    rig.ended_well()


@pytest.mark.parametrize("stored", ["made from another file", "made from the same file"])
def test_the_records_handoff_missed_once_is_not_replaced_by_the_package_stores(
    stored: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    legacy = rig.share.legacy_inbox / ITEM
    _handoff(legacy, {"sizeBytes": 1} if stored == "made from another file" else None)
    real, missed = library.has_handoff, []

    def has_handoff(inbox: Path) -> bool:
        if inbox == rig.inbox and not missed:
            missed.append(inbox)
            return False
        return real(inbox)

    monkeypatch.setattr(library, "has_handoff", has_handoff)
    rig.run()
    assert missed and len(rig.broker.stop.waited) == 1
    rig.ended_well()
    assert legacy.is_dir()


def test_a_stale_look_at_an_inbox_that_never_was_keeps_nothing_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    assert not rig.share.legacy_inbox.exists()      # a store that never had a v1 handoff
    real, met = Path.stat, []

    def stat(path: Path, **kwargs):
        if path == rig.share.legacy_inbox / ITEM / "prepared.mkv" and not met:
            met.append(path)
            raise _fails(errno.ESTALE, path)
        return real(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    rig.run()
    assert met and rig.broker.stop.waited == []
    rig.ended_well()


# -------------------------------------- the start's sweep and a run at once

def test_a_file_a_removal_names_is_no_missing_program(tmp_path: Path) -> None:
    gone = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), "seg-00001.m4s")
    machine.check(gone, tmp_path)                    # raises nothing to wait for


@pytest.mark.parametrize("job", ITEMS)
def test_the_start_and_a_run_remove_the_same_old_staging_folder_at_once(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    stage = rig.share.staging if rig.v2 else pk._item_root(ITEM, "movie") / pk.STAGING_DIR
    (stage / "version" / "hls").mkdir(parents=True)        # a run that died long ago
    (stage / "version" / "hls" / "seg-00001.m4s").write_bytes(b"x")
    (stage / pk.SENTINEL).write_text("{}")
    os.utime(stage / pk.SENTINEL, (0, 0))
    unlink, met = os.unlink, []

    def flock(*_args) -> None:            # or the sweep would wait for the run
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))

    monkeypatch.setattr(fcntl, "flock", flock)

    def sweeps() -> None:
        pk.sweep_leftovers(0, stale_after_seconds=600)
        library.sweep_staging(rig.share.work, stale_after_seconds=600)

    def at_once(path, *args, **kwargs):
        # The run is about to remove the sentinel: by it the sweep still sees
        # an old folder, and removes all of it under the run's hands.
        if Path(path).name == pk.SENTINEL and not met \
                and threading.current_thread() is threading.main_thread():
            met.append(path)
            start = threading.Thread(target=sweeps)
            start.start()
            start.join()
            assert not stage.exists()
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", at_once)
    rig.run()
    assert met and rig.broker.stop.waited == [] and rig.catalog.errors == []
    rig.ended_well()


# ----------------------------------------------- what else stands for a wait

@pytest.mark.parametrize("number", [errno.ESTALE, errno.ENOTCONN], ids=["stale", "not-connected"])
@pytest.mark.parametrize("job", ITEMS)
def test_a_handle_the_share_no_longer_knows_fails_no_title(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    met: list[int] = []

    def fails(*_args, **_kwargs):
        if not met:
            met.append(number)
            raise _fails(number, rig.share.lib / "a-file-that-is-not-there")

    rig.binaries.hooks.append(fails)
    rig.run()
    assert met and len(rig.broker.stop.waited) == 1
    _went_well(rig)


# ---------------------------------------------- a look that itself raises

@pytest.mark.parametrize("code", [errno.ESTALE, errno.EIO, errno.EACCES, errno.EHOSTDOWN],
                         ids=["stale", "io", "denied", "host-down"])
@pytest.mark.parametrize("when", ["at the step", "in the wait"])
@pytest.mark.parametrize("job", [*ITEMS, "add-v2"])
def test_a_look_at_the_share_that_raises_is_waited_out(
    job: str, when: str, code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    _lost_after_the_record(rig, tmp_path, monkeypatch)
    stat, raised = os.stat, []

    def looks(path, *args, **kwargs):
        if isinstance(path, str | os.PathLike) and Path(path).is_relative_to(rig.share.lib):
            waited = len(rig.broker.stop.waited)
            if waited == 2 if when == "in the wait" \
                    else waited < 2 and os.path.isdir(tmp_path / "away"):
                raised.append(path)
                raise _fails(code, path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", looks)
    logs = rig.run()                 # the loop goes on: nothing raises out of it
    assert raised and len(rig.broker.stop.waited) == 3
    # By the look itself, not by the loop's guard.
    assert not [line for line in logs if line["event"] == "packager.look_failed"]
    _went_well(rig)
    assert rig.catalog.posts == 1 and not rig.inbox.exists()


@pytest.mark.parametrize("ends", ["the look works again", "the catalog gives the step up"])
def test_a_recheck_that_raises_ends_no_loop(
    ends: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loop's own guard, whatever the look is: said once, and waited on."""
    rig = _rig("item-v2", tmp_path, monkeypatch)
    again = ends == "the look works again"
    _lost_after_the_record(rig, tmp_path, monkeypatch, back_at=5 if again else 0)
    real, calls = library.encoded_again, []

    def encoded_again(handoffs):
        calls.append(1)              # the first is the step's own, then the wait's
        if len(calls) > 1 and (len(calls) <= 4 or not again):
            raise ValueError("anything")
        return real(handoffs)

    lost = rig.broker.stop.on_wait

    def on_wait(waits: int) -> None:
        lost(waits)
        if waits == 3 and not again:
            rig.catalog.steps["package"] = "failed"

    rig.broker.stop.on_wait = on_wait
    monkeypatch.setattr(library, "encoded_again", encoded_again)
    said = [line["event"] for line in rig.run()]
    assert said.count("packager.look_failed") == 1 and rig.broker.committed == 1
    if again:
        assert len(rig.broker.stop.waited) == 5
        rig.ended_well()
    else:                            # by the rules of the wait: the next report
        assert said.count("packager.wait_over") == 1 and rig.catalog.errors == []
        assert rig.catalog.steps["package"] == "failed"


@pytest.mark.parametrize("job", ITEMS)
def test_a_look_at_the_handoff_that_raises_at_the_start_leaves_nothing_behind(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    stat, met = os.stat, []

    def looks(path, *args, **kwargs):
        if not met and isinstance(path, str | os.PathLike) \
                and Path(path) == rig.inbox / "renditions.json":
            met.append(path)
            raise _fails(errno.EIO, path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", looks)
    rig.run()
    assert met and rig.broker.stop.waited == []
    rig.ended_well()
