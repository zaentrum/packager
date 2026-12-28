"""A rename that lands late. A run on a storage of several is killed when its
storage goes away, and the rename it had sent is carried out all the same once
the server is back: at any moment, among the steps of whatever comes next. It
may cost nothing: not the original, of which there is one, and not the title.

A share renames by the folders' handles and a name in each, not by paths, so
here the killed run's two folders are kept open and the rename is made in
them. A folder removed since takes nothing, and neither does another one made
under its name."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from test_catalog_away import Message, Rig
from test_interrupted import _rig
from test_library_flow import SOURCE, VERSION, _Killed
from test_record_never_over import _no_links
from test_subtitle_files_away import COPY, _short, _source_is_whole

from packager import library, storage
from packager import packager as pk

# Every way a run asks the storage about a name, or changes one.
CALLS = ("rename", "replace", "link", "unlink", "rmdir", "mkdir", "scandir", "listdir",
         "lstat", "stat")


class Late:
    """The killed run's rename, and when it lands: before the `at`-th call of
    what comes next (0: before all of it) that names a file of the library."""

    def __init__(self, rig: Rig) -> None:
        self.lib, self.film = rig.share.lib, rig.share.original
        self.sent: tuple[str, str] | None = None
        self._folders: tuple[int, int] | None = None
        self._real = os.rename

    @contextmanager
    def kills(self, number: int) -> Iterator[None]:
        """The run is killed at its `number`-th rename, sent and not carried
        out. `sent` stays None where it makes fewer."""
        count = [0]

        def wrap(real: Callable) -> Callable:
            def rename(src: object, dst: object, **kw: object) -> None:
                if Path(str(src)).is_relative_to(self.lib):
                    count[0] += 1
                    if count[0] == number:
                        self._send(Path(str(src)), Path(str(dst)))
                        raise _Killed
                real(src, dst, **kw)
            return rename

        with pytest.MonkeyPatch.context() as m:
            m.setattr(os, "rename", wrap(os.rename))
            m.setattr(os, "replace", wrap(os.replace))
            yield

    def _send(self, src: Path, dst: Path) -> None:
        self.sent = (str(src.relative_to(self.lib)), str(dst.relative_to(self.lib)))
        self._folders = (os.open(src.parent, os.O_RDONLY), os.open(dst.parent, os.O_RDONLY))

    def land(self) -> None:
        if self._folders is None or self.sent is None:
            return
        (a, b), self._folders = self._folders, None
        with suppress(OSError):
            self._real(Path(self.sent[0]).name, Path(self.sent[1]).name,
                       src_dir_fd=a, dst_dir_fd=b)
        os.close(a)
        os.close(b)

    @contextmanager
    def lands(self, at: int, names: tuple[str, ...]) -> Iterator[list[int]]:
        """What runs in here meets the rename at its `at`-th call of `names`;
        how many it made is in the list."""
        count = [0]

        def wrap(real: Callable) -> Callable:
            def call(*args: object, **kw: object) -> object:
                path = args[0] if args else "."
                if not isinstance(path, int) and (
                        kw or Path(os.fspath(path)).is_relative_to(self.lib)):
                    count[0] += 1
                    if count[0] == at:
                        self.land()
                return real(*args, **kw)
            return call

        if at == 0:
            self.land()
        with pytest.MonkeyPatch.context() as m:
            for name in names:
                m.setattr(os, name, wrap(getattr(os, name)))
            yield count


def _one_of_several(root: Path, mp: pytest.MonkeyPatch) -> None:
    (root / storage.MARK).write_text(json.dumps(
        {"platform": "platform", "storage": "storage", "name": "media"}))
    mp.setattr(storage, "current", storage.Storage("storage", "media", "platform", str(root)))
    mp.setattr(storage, "_was_away", False)


def _several(kind: str, folder: Path, mp: pytest.MonkeyPatch) -> Rig:
    """A title whose storage is the share, its run in this process."""
    rig = _rig(kind, folder, mp)
    _one_of_several(rig.share.lib, mp)
    mp.setattr(library, "_waits", lambda _path: None)
    if kind == "add-v2":            # the catalog names the copy in the title's record
        rig._record["subtitleFiles"][0]["path"] = str(rig.share.source_dir / "subtitle-1.en.srt")
    return rig


def _films(rig: Rig, film: bytes) -> list[Path]:
    return [p for p in rig.share.lib.rglob("*") if p.is_file() and p.read_bytes() == film]


def _run_until_done(rig: Rig) -> None:
    for _ in range(3):
        rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
        rig.run()
        if rig.catalog.steps[rig.step] == "done":
            return


# Who meets it: the title's next run, or the clean-up at the start, with the
# next run after it.
def _next_run(rig: Rig) -> None:
    _run_until_done(rig)


def _sweep(rig: Rig) -> None:
    library.sweep_staging(rig.share.work, stale_after_seconds=0)


def _ended_with_its_original_in_staging(rig: Rig) -> None:
    """An earlier run died between its last two renames: the one that is
    killed now begins with that one's original, and renames it back."""
    late = Late(rig)
    for number in range(1, 20):
        with late.kills(number), suppress(_Killed):
            rig.run()
        if late.sent is not None and late.sent[1].startswith("movies/") \
                and "/versions/" in late.sent[1]:
            break
        late.land()
        late.sent = None
    assert not rig.share.original.exists() and not rig.share.version_dir.exists()
    assert (rig.share.staging / "version" / "original.mkv").is_file()


def _beside_an_attached_subtitle(rig: Rig) -> None:
    """The version holds a subtitle the catalog attached: the package's go
    into its folder one by one."""
    text = b"WEBVTT\n"
    subs = rig.share.version_dir / "subs"
    subs.mkdir()
    (subs / f"attached-{hashlib.sha256(text).hexdigest()}.en.vtt").write_bytes(text)


# kind of run, what it finds when it begins
RUNS = {
    "add beside a subtitle": ("add-v2", _beside_an_attached_subtitle),
    "item": ("item-v2", None),
    "take-in": ("takein-v2", None),
    "add": ("add-v2", None),
    "item after a dead one": ("item-v2", _ended_with_its_original_in_staging),
    "take-in after a dead one": ("takein-v2", _ended_with_its_original_in_staging),
}
MET_BY = {"the next run": _next_run, "the clean-up": _sweep}


def one(folder: Path, run: str, number: int, met_by: str, at: int,
        names: tuple[str, ...]) -> tuple[tuple[str, str] | None, int]:
    """One order of events: the rename sent (None: the run makes fewer), and
    how many calls the one that met it made."""
    kind, first = RUNS[run]
    with pytest.MonkeyPatch.context() as mp:
        rig = _several(kind, folder, mp)
        original = rig.share.original if kind != "add-v2" \
            else rig.share.version_dir / "original.mkv"
        film = original.read_bytes()
        if first is not None:
            first(rig)
        late = Late(rig)
        with late.kills(number), suppress(_Killed):
            rig.run()
        if late.sent is None:
            return None, 0
        with late.lands(at, names) as calls:
            MET_BY[met_by](rig)
        what = (run, late.sent, met_by, at)
        assert len(_films(rig, film)) == 1, what
        if rig.catalog.steps[rig.step] != "done":
            _run_until_done(rig)
        late.land()                                  # later than all of it
        assert _films(rig, film) == [rig.share.version_dir / "original.mkv"], what
        assert rig.catalog.steps[rig.step] == "done", (what, rig.catalog.errors)
        assert rig.catalog.errors == [], what
        # A run killed once its step was done leaves the clean-up its rest.
        library.sweep_staging(rig.share.work, stale_after_seconds=-60)
        assert not rig.share.staging.exists(), what
        if not rig.takein:
            assert library.verify_chain(rig.share.version_dir, "version.json") is None, what
        assert (rig.share.source_dir / library.SUMS).is_file(), what
    shutil.rmtree(folder)
    return late.sent, calls[0]


# The renames of the table, by what they give a new place. Those a run makes
# among its drafts bring nothing of worth anywhere.
OF_A_DEAD_ONE = ["version.ended", "Sintel (2010).mkv"]
RENAMES = {
    "item": [SOURCE, library.ORIGINAL_NOTE, "original.mkv", VERSION],
    "take-in": [SOURCE, library.ORIGINAL_NOTE, "original.mkv", VERSION],
    "add": ["hls", "subs", "trickplay", *library.CHAIN],
    "add beside a subtitle": ["hls", "0.vtt", "trickplay", *library.CHAIN],
    "item after a dead one": OF_A_DEAD_ONE,
    "take-in after a dead one": OF_A_DEAD_ONE,
}


@pytest.mark.parametrize("met_by", MET_BY)
@pytest.mark.parametrize("run", RUNS)
def test_a_rename_that_lands_late_costs_nothing(run: str, met_by: str, tmp_path: Path) -> None:
    # Before every change the next one makes on the storage and every listing,
    # while it deals with what the killed one left, before one in fifteen
    # after that, and after all of it.
    names = tuple(n for n in CALLS if n not in ("stat", "lstat"))
    left = list(RENAMES[run])
    for number in range(1, 30):
        rename, calls = one(tmp_path / "all", run, number, met_by, 10**9, names)
        if rename is None or not left:
            break
        if Path(rename[1]).name != left[0]:
            continue
        del left[0]
        for at in range(calls + 1):
            if at <= 30 or at % 15 == 0:
                one(tmp_path / "at", run, number, met_by, at, names)
    assert left == []


@pytest.mark.parametrize("name", ["source", "extra"])
def test_what_a_dead_run_built_comes_into_the_record_whole_or_not_at_all(
        name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    whole, landed = {"a", "b", "c"}, 0
    for at in range(200):
        with pytest.MonkeyPatch.context() as mp:
            rig = _several("item-v2", tmp_path / str(at), mp)
            built, record = rig.share.staging / name, rig.share.lib / "record"
            built.mkdir(parents=True)
            record.mkdir()
            (rig.share.staging / pk.SENTINEL).write_text("{}")
            for file in whole:
                (built / file).write_text(file)
            late = Late(rig)
            late._send(built, record / name)
            with late.lands(at, CALLS) as calls:
                library.sweep_staging(rig.share.work, stale_after_seconds=0)
            late.land()
            assert not rig.share.staging.exists()
            if (record / name).exists():
                landed += 1
                assert set(os.listdir(record / name)) == whole, at
        if calls[0] < at:
            break
    assert landed and calls[0] < at


def test_an_original_that_goes_back_between_two_looks_is_back(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged, came_from = tmp_path / "version.ended" / "original.mkv", tmp_path / "film.mkv"
    staged.parent.mkdir()
    staged.write_text("film")
    real = os.path.lexists

    def lexists(path: object) -> bool:
        there = real(path)
        if path == staged and there:
            os.rename(staged, came_from)
        return there

    monkeypatch.setattr(os.path, "lexists", lexists)
    assert library._put_back(staged, came_from) and came_from.read_text() == "film"


def test_a_draft_that_comes_into_a_folder_being_removed_goes_with_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _several("item-v2", tmp_path, monkeypatch)
    folder = rig.share.work / "drafts"
    folder.mkdir()
    real, came = os.rmdir, []

    def rmdir(path: object, **kw: object) -> None:
        if not came:
            came.append(path)
            (folder / "draft").write_text("late")
        real(path, **kw)

    monkeypatch.setattr(os, "rmdir", rmdir)
    pk._rmtree(folder)
    assert came and not folder.exists()


def test_a_draft_that_lands_late_is_never_the_next_runs(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _several("item-v2", tmp_path, monkeypatch)
    note = rig.share.staging / library.ORIGINAL_NOTE
    note.parent.mkdir(parents=True)
    late, fsync = Late(rig), os.fsync
    with late.kills(1), suppress(_Killed):
        library._write_down(note, {"of": "the killed run"})

    def lands(fd: int) -> None:         # the next one's draft is there, not yet renamed
        late.land()
        fsync(fd)

    monkeypatch.setattr(os, "fsync", lands)
    library._write_down(note, {"of": "the next run"})
    assert json.loads(note.read_bytes()) == {"of": "the next run"}


def test_an_add_that_fails_moves_nothing_back_and_is_completed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A rename back that landed late would take a part out of the package.
    rig = _several("add-v2", tmp_path, monkeypatch)
    real, failed = os.rename, []

    def rename(src: object, dst: object, **kw: object) -> None:
        if Path(str(dst)) == rig.share.version_dir / library.SUMS and not failed:
            failed.append(dst)
            raise OSError(5, "Input/output error", str(dst))
        real(src, dst, **kw)

    monkeypatch.setattr(os, "rename", rename)
    rig.run()
    assert failed and rig.catalog.steps["package"] == "failed"
    assert {"hls", "subs", "trickplay"} <= {p.name for p in rig.share.version_dir.iterdir()}
    rig.catalog.errors.clear()
    _run_until_done(rig)
    assert rig.catalog.errors == [] and rig.package_whole() and rig.binaries.builds == 1


def test_an_add_whose_files_did_not_reach_the_disk_is_built_again(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The storage goes while the package is flushed, and a segment's bytes
    are lost: the flush says so once, and the next one no more. The run that
    failed can't clear up, as its storage is away."""
    rig = _several("add-v2", tmp_path, monkeypatch)
    lib, away = rig.share.lib, tmp_path / "away"
    segment = Path("hls") / "a0" / "seg-00001.m4s"
    good: list[bytes] = []
    fsync, sleep = os.fsync, time.sleep

    def fails_once(fd: int) -> None:
        staged = rig.share.staging / "version"
        if not good and (staged / library.COMPLETE).exists():
            good.append((staged / segment).read_bytes())
            (staged / segment).write_bytes(bytes(len(good[0])))
            lib.rename(away)
            lib.mkdir()
            raise OSError(5, "Input/output error")
        fsync(fd)

    def comes_back(seconds: float) -> None:
        if away.exists():
            lib.rmdir()
            away.rename(lib)
        else:
            sleep(seconds)

    monkeypatch.setattr(os, "fsync", fails_once)
    monkeypatch.setattr(time, "sleep", comes_back)
    _run_until_done(rig)
    assert good and rig.catalog.steps["package"] == "done" and rig.binaries.builds == 2
    assert (rig.share.version_dir / segment).read_bytes() == good[0]


def test_an_add_that_was_not_on_the_disk_is_swept(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # None of its renames was sent: nothing may still land.
    rig = _several("add-v2", tmp_path, monkeypatch)

    def killed(*_folders: Path) -> None:
        raise _Killed

    with pytest.MonkeyPatch.context() as mp, suppress(_Killed):
        mp.setattr(storage, "flush", killed)
        rig.run()
    assert (rig.share.staging / "version" / library.COMPLETE).is_file()
    assert library.sweep_staging(rig.share.work, stale_after_seconds=-60) == 1


def test_the_late_clean_up_of_an_add_that_failed_costs_no_title(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first rename of an add fails, and the run is killed at the next
    one it sends, whichever that is: it lands among the next run's."""
    for at in range(60):
        with pytest.MonkeyPatch.context() as mp:
            rig = _several("add-v2", tmp_path / str(at), mp)
            late = Late(rig)
            rename, failed = os.rename, []

            def fails(src: object, dst: object, rename: Callable = rename,
                      failed: list = failed, late: Late = late, rig: Rig = rig) -> None:
                if failed:
                    if late.sent is None:
                        late._send(Path(str(src)), Path(str(dst)))
                    raise _Killed
                if Path(str(dst)) == rig.share.version_dir / "hls":
                    failed.append(dst)
                    raise OSError(5, "Input/output error", str(dst))
                rename(src, dst)

            with pytest.MonkeyPatch.context() as m, suppress(_Killed):
                m.setattr(os, "rename", fails)
                rig.run()
            assert failed
            rig.catalog.errors.clear()
            with late.lands(at, CALLS) as calls:
                _run_until_done(rig)
            assert rig.catalog.steps["package"] == "done" and rig.catalog.errors == [], at
            assert rig.binaries.builds == 1 and rig.package_whole()
        if late.sent is None or calls[0] < at:
            break


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2"])
def test_a_packager_that_knows_no_folder_aside_touches_no_original_there(
        kind: str, tmp_path: Path) -> None:
    """An older one, after a rollback: it goes by the note, puts back what
    that says is in version/, and leaves a folder whose note says anything
    else. So wherever this one is killed while it puts an original back, the
    note names its place, or one the other one doesn't know."""
    seen = set()
    for number in range(1, 20):
        for carried_out in (False, True):
            with pytest.MonkeyPatch.context() as mp:
                rig = _several(kind, tmp_path / f"{number}-{carried_out}", mp)
                film = rig.share.original.read_bytes()
                _ended_with_its_original_in_staging(rig)
                late = Late(rig)
                with late.kills(number), suppress(_Killed):
                    rig.run()
                if carried_out:
                    late.land()
                [there] = _films(rig, film)
                staging = rig.share.staging
                if there.is_relative_to(staging):
                    note = json.loads((staging / library.ORIGINAL_NOTE).read_bytes())
                    to = Path(note["to"])
                    assert note["from"] == str(rig.share.original)
                    assert to == there or to.parent != staging / "version", number
                    seen.add((there.parent.name, to.parent.name))
        if late.sent is None:
            break
    assert seen == {("version", "version"), ("version", "version.ended"),
                    ("version.ended", "version.ended")}


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2"])
def test_an_original_aside_goes_back_with_one_storage_too(
        kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The further storages are taken away again after a run put a dead one's
    folder aside."""
    rig = _several(kind, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    _ended_with_its_original_in_staging(rig)
    late = Late(rig)
    for to in (library.ORIGINAL_NOTE, "version.ended"):
        with late.kills(1), suppress(_Killed):
            rig.run()
        assert late.sent is not None and Path(late.sent[1]).name == to
        late.land()
    held = rig.share.staging / "version.ended" / "original.mkv"
    assert held.read_bytes() == film
    monkeypatch.setattr(storage, "current", None)

    rig.share.original.write_text("another file")   # it can't go back: the step says where it is
    rig.run()
    assert held.read_bytes() == film and str(held) in rig.catalog.errors[0]
    rig.share.original.unlink()
    rig.catalog.errors.clear()
    _run_until_done(rig)
    assert _films(rig, film) == [rig.share.version_dir / "original.mkv"]
    assert rig.catalog.errors == [] and rig.catalog.steps[rig.step] == "done"


@pytest.mark.parametrize("links", [True, False])
def test_a_copy_put_into_a_source_record_is_never_taken_out_again(
        links: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A removal that landed late would take the next run's copy. The one
    that is left is the next run's, by its bytes."""
    rig = _short("item-v2", tmp_path, monkeypatch)
    _one_of_several(rig.share.lib, monkeypatch)
    if not links:
        _no_links(monkeypatch, errno.EOPNOTSUPP)
    copy, replace, unlink = rig.share.source_dir / COPY, os.replace, os.unlink
    failed, removed = [], []

    def fails_once(src: object, dst: object, **kw: object) -> None:
        if Path(str(dst)) == rig.share.source_dir / "source.json" and not failed:
            failed.append(copy.read_bytes())
            raise OSError(5, "Input/output error", str(dst))
        replace(src, dst, **kw)

    def noted(path: object, **kw: object) -> None:
        removed.append(str(path))
        unlink(path, **kw)

    monkeypatch.setattr(os, "replace", fails_once)
    monkeypatch.setattr(os, "unlink", noted)
    rig.run()
    assert failed == [rig.share.srt.read_bytes()] and copy.read_bytes() == failed[0]
    rig.catalog.errors.clear()
    _run_until_done(rig)
    assert rig.catalog.errors == [] and _source_is_whole(rig.share.source_dir) == [COPY]
    assert str(copy) not in removed


def test_a_copy_without_a_link_comes_into_a_source_record_whole(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Never written there: a killed run would leave half of it under its name.
    _one_of_several(tmp_path, monkeypatch)
    _no_links(monkeypatch, errno.EOPNOTSUPP)
    staged, there = tmp_path / "staged", tmp_path / "there"
    staged.write_text("the copy")
    inode = staged.stat().st_ino
    assert library._place_new(staged, there)
    assert there.stat().st_ino == inode and not staged.exists()
    staged.write_text("another")
    assert not library._place_new(staged, there) and there.read_text() == "the copy"


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2"])
def test_an_original_that_comes_while_its_folder_is_removed_stops_that(
        kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # And one that can't go back is named on the step.
    rig = _several(kind, tmp_path, monkeypatch)
    film = rig.share.original.read_bytes()
    staging = rig.share.staging
    (staging / "version").mkdir(parents=True)
    (staging / pk.SENTINEL).write_text("{}")
    real = os.rmdir

    def rmdir(path: object, **kw: object) -> None:
        if Path(str(path)).name.startswith("version") and not (
                Path(str(path)) / "original.mkv").exists():
            Path(str(path), "original.mkv").write_bytes(film)      # with no note
        real(path, **kw)

    monkeypatch.setattr(os, "rmdir", rmdir)
    library.sweep_staging(rig.share.work, stale_after_seconds=0)
    held = staging / "version.ended" / "original.mkv"
    assert held.read_bytes() == film
    rig.run()
    assert held.read_bytes() == film and rig.catalog.steps[rig.step] == "failed"
    assert str(held) in rig.catalog.errors[0]


@pytest.mark.parametrize("kind", ["item-v2", "takein-v2"])
def test_a_rename_carried_out_and_answered_with_no_such_file_is_done(
        kind: str, tmp_path: Path) -> None:
    # The server goes after it renamed and before it answered: the client asks
    # again, and the name is gone.
    done = []
    for number in range(1, 30):
        with pytest.MonkeyPatch.context() as mp:
            rig = _several(kind, tmp_path / str(number), mp)
            real, count, answered = os.rename, [0], []

            def rename(src: object, dst: object, real: Callable = real, number: int = number,
                       count: list = count, answered: list = answered) -> None:
                real(src, dst)
                count[0] += 1
                if count[0] == number:
                    answered.append(Path(str(dst)).name)
                    raise FileNotFoundError(2, "No such file or directory", str(src), None,
                                            str(dst))

            mp.setattr(os, "rename", rename)
            rig.run()
            if not answered:
                break
            if answered[0] in ("original.mkv", rig.share.version_dir.name,
                               rig.share.source_dir.name):
                done += answered
                assert rig.catalog.steps[rig.step] == "done" and rig.catalog.errors == []
                assert rig.broker.stop.waited == []        # and nothing was made again
                assert (rig.share.version_dir / "original.mkv").is_file()
    assert len(done) == 3
