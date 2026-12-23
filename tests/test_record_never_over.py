"""A source record is completed without writing over anything, on a storage
with or without hard links and locks; no step is done over a record that is
not whole; and one file that never reads does not hold the queue.

On the rig of test_catalog_away.py."""

from __future__ import annotations

import builtins
import errno
import io
import json
import os
from pathlib import Path

import pytest
from test_catalog_away import COMPLETE
from test_completion_at_once import _copies, _other_file
from test_interrupted import _went_well
from test_subtitle_files_away import (
    COPY,
    JOBS,
    REUSING,
    _looks,
    _rig,
    _short,
    _source_is_whole,
)

from packager import library, records
from packager import libv2_records as rec
from packager import packager as pk

OTHER = "another file\n"


class Enough(Exception):
    pass


def _lstat_fails(mp: pytest.MonkeyPatch, path: Path, number: int, times: int) -> list[int]:
    """The lstat of one file fails `times` times; returns how often it still will."""
    left = [times]
    real = os.lstat

    def lstat(seen, *args, **kwargs):
        if str(seen) == str(path) and left[0]:
            left[0] -= 1
            raise OSError(number, os.strerror(number), str(seen))
        return real(seen, *args, **kwargs)

    mp.setattr(os, "lstat", lstat)
    return left


def _no_links(mp: pytest.MonkeyPatch, number: int) -> None:
    def link(src, dst, *args, **kwargs):
        raise OSError(number, os.strerror(number), str(src))

    mp.setattr(os, "link", link)


def _after_the_record_is_read(mp: pytest.MonkeyPatch, do) -> None:
    """`do` once, between a run's read of the record and its writes."""
    completion, done = library._completion, []

    def read(*args):
        source = completion(*args)
        if not done:
            done.append(1)
            do()
        return source

    mp.setattr(library, "_completion", read)


# ------------------------------------------------------------ never over a file

@pytest.mark.parametrize("links", [None, errno.EPERM, errno.EOPNOTSUPP],
                         ids=["linked", "no-links-eperm", "no-links-eopnotsupp"])
@pytest.mark.parametrize("job", REUSING)
def test_a_file_put_there_meanwhile_is_never_written_over(
    job: str, links: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The look before the placing says there is nothing."""
    rig = _short(job, tmp_path, monkeypatch)
    taken = rig.share.source_dir / COPY
    if links:
        _no_links(monkeypatch, links)
    digest_at = library._digest_at
    blind: list[int] = []

    def put() -> None:
        taken.write_text(OTHER)
        blind.append(1)

    def looked(path: Path):
        if path == taken and blind:
            blind.pop()
            return None
        return digest_at(path)

    _after_the_record_is_read(monkeypatch, put)
    monkeypatch.setattr(library, "_digest_at", looked)
    rig.run()
    assert not blind and taken.read_text() == OTHER
    _went_well(rig)


@pytest.mark.parametrize("links", [errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS])
@pytest.mark.parametrize("job", REUSING)
def test_a_storage_without_hard_links_still_gets_the_copy(
    job: str, links: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    _no_links(monkeypatch, links)
    rig.run()
    _went_well(rig)
    assert _source_is_whole(rig.share.source_dir) == [COPY]
    assert (rig.share.source_dir / COPY).read_bytes() == rig.share.srt.read_bytes()


def test_a_copy_without_a_link_is_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src, dst = tmp_path / "staged", tmp_path / "placed"
    src.write_bytes(b"the copy\n")
    _no_links(monkeypatch, errno.EPERM)
    read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: b"the co" if p == dst else read(p))
    with pytest.raises(pk.PackageError, match="not the bytes"):
        library._place_new(src, dst)
    assert not dst.exists()


@pytest.mark.parametrize("number", [errno.EIO, errno.ESTALE], ids=["io", "stale"])
@pytest.mark.parametrize("job", REUSING)
def test_a_look_that_fails_is_waited_for_and_no_damaged_record(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch, keeps=1)
    left = _lstat_fails(monkeypatch, rig.share.source_dir / records.PROBE_FILE, number, 1)
    rig.run()
    assert left == [0] and len(rig.broker.stop.waited) == 1
    _went_well(rig)


def test_a_look_that_is_denied_is_no_free_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "subtitle-1.en.srt"
    assert library._digest_at(path) is None
    _lstat_fails(monkeypatch, path, errno.EACCES, 2)        # and at the second look
    with pytest.raises((OSError, pk.PackageError)):
        library._digest_at(path)


@pytest.mark.parametrize("job", REUSING)
def test_no_copy_is_placed_into_a_record_that_moved(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another run completed the record since this one read it: seen before
    the first copy, not after it."""
    rig = _short(job, tmp_path, monkeypatch)
    sdir = rig.share.source_dir
    placed: list[str] = []
    place = library._place_new

    def counted(src: Path, dst: Path) -> bool:
        placed.append(dst.name)
        return place(src, dst)

    def another() -> None:
        """The other run's copy takes a name this run does not want."""
        draft = tmp_path / "theirs.srt"
        draft.write_text(OTHER)
        theirs = pk._SubtitleFile(_other_file(rig), "ger", "", False)
        entry = library._sidecar_entry(sdir.name, 2, draft, theirs)
        (sdir / entry["file"].rsplit("/", 1)[1]).write_text(OTHER)
        doc = json.loads((sdir / records.SOURCE_RECORD).read_text())
        doc["sidecars"].append(entry)
        body = rec.json_bytes(doc)
        (sdir / records.SOURCE_RECORD).write_bytes(body)
        sums, _ = rec.checksums([
            rec.record_entry(records.SOURCE_RECORD, body),
            rec.record_entry(records.PROBE_FILE, (sdir / records.PROBE_FILE).read_bytes()),
            rec.record_entry("subtitle-2.de.srt", OTHER.encode())])
        (sdir / library.SUMS).write_bytes(sums)

    monkeypatch.setattr(library, "_place_new", counted)
    _after_the_record_is_read(monkeypatch, another)
    rig.run()
    _went_well(rig)
    assert len(placed) == 1, placed
    assert len(_source_is_whole(sdir)) == 2


@pytest.mark.parametrize("job", REUSING)
def test_a_copy_changed_after_it_was_placed_is_not_done_over(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    sdir = rig.share.source_dir
    replace = os.replace
    done: list[int] = []

    def replaced(src, dst, *args, **kwargs):
        out = replace(src, dst, *args, **kwargs)
        if Path(dst) == sdir / library.SUMS and not done:
            done.append(1)
            (sdir / COPY).write_text(OTHER)
        return out

    monkeypatch.setattr(os, "replace", replaced)
    rig.run()
    [error] = rig.catalog.errors
    assert COPY in error and "not whole" in error, error
    assert rig.catalog.steps[rig.step] == "failed"


@pytest.mark.parametrize("number", [errno.EIO, errno.ENOENT], ids=lambda n: errno.errorcode[n])
def test_a_whole_version_says_which_file_it_could_not_read(
    number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    srt = Path(rig.record(rig.catalog)["subtitleFiles"][0]["path"])
    with monkeypatch.context() as hooks:
        _looks(hooks, srt, lambda: number)
        logs = rig.run()
    said = [e["path"] for e in logs if e["event"] == "packager.library.sidecar_not_read"]
    assert said == [str(srt)]


# ----------------------------------------------------------------------- a lock

def _lock_of(rig) -> Path:
    path = rig.share.work / "staging" / f".source-{rig.share.source_dir.name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize("number", [errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS, errno.EACCES,
                                    errno.EPERM, errno.EINVAL, errno.EIO, errno.ESTALE],
                         ids=lambda n: errno.errorcode[n])
@pytest.mark.parametrize("where", ["flock", "open"])
@pytest.mark.parametrize("job", REUSING)
def test_a_storage_that_refuses_the_lock_is_completed_all_the_same(
    job: str, where: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    def flock(*_args) -> None:
        raise OSError(number, os.strerror(number))

    def opened(path, *args, **kwargs):
        if str(path).endswith(".lock"):
            raise OSError(number, os.strerror(number), str(path))
        return real(path, *args, **kwargs)

    rig = _short(job, tmp_path, monkeypatch)
    real = os.open
    if where == "flock":
        monkeypatch.setattr(fcntl, "flock", flock)
    else:
        monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(library, "_lock_refused", [])
    rig.run()
    _went_well(rig)
    assert rig.broker.stop.waited == []
    assert _source_is_whole(rig.share.source_dir) == [COPY]
    assert library._lock_refused == [number]


@pytest.mark.parametrize("job", REUSING)
def test_a_lock_file_this_user_may_not_write_is_gone_on_without(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    lock = _lock_of(rig)
    lock.write_text("")
    lock.chmod(0o444)
    rig.run()
    _went_well(rig)
    assert _source_is_whole(rig.share.source_dir) == [COPY]


def test_a_refused_lock_is_logged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    import structlog

    def flock(*_args) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(library, "_lock_refused", [])
    with structlog.testing.capture_logs() as logs:
        for i in range(2):
            with library._locked(tmp_path / f"s{i}", tmp_path):
                pass
    assert [e["event"] for e in logs] == ["packager.library.no_lock"]


def test_a_lock_that_fails_to_close_fails_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    close = os.close
    done: list[int] = []

    def closed(fd: int) -> None:
        close(fd)
        done.append(fd)
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as hooks, library._locked(tmp_path / "s", tmp_path):
        hooks.setattr(os, "close", closed)
    assert len(done) == 1


@pytest.mark.parametrize("job", REUSING)
def test_the_record_is_written_under_the_lock(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    rig = _short(job, tmp_path, monkeypatch)
    held: list[bool] = []
    replace = os.replace

    def replaced(src, dst, *args, **kwargs):
        if Path(dst) == rig.share.source_dir / records.SOURCE_RECORD:
            with open(_lock_of(rig), "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replaced)
    rig.run()
    _went_well(rig)
    assert held == [True]


@pytest.mark.parametrize("job", REUSING)
def test_a_lock_another_keeps_is_not_waited_for_for_ever(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    rig = _short(job, tmp_path, monkeypatch)
    monkeypatch.setattr(library, "_LOCK_SECONDS", 0.05)
    with open(_lock_of(rig), "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        rig.run()
    _went_well(rig)
    assert _source_is_whole(rig.share.source_dir) == [COPY]


# ------------------------------------------------- never done over a half record

def _another_completion_between(rig, mp: pytest.MonkeyPatch, *, ours: bool) -> None:
    """Another run, without the lock, writes its source.json between this run's
    source.json and checksums: the record ends with its list and our sums. Its
    list has this run's copy in it where it read the record after that copy was
    listed (`ours`), else not."""
    sdir = rig.share.source_dir
    replace = os.replace
    done: list[int] = []

    def replaced(src, dst, *args, **kwargs):
        if Path(dst) == sdir / library.SUMS and not done:
            done.append(1)
            doc = json.loads((sdir / records.SOURCE_RECORD).read_text())
            second = sdir / "subtitle-2.de.srt"
            second.write_text(OTHER)
            entry = {**doc["sidecars"][-1], "file": f"{doc['sidecars'][-1]['file']}"
                     .replace("subtitle-1.en.srt", second.name),
                     "sha256": rec.sha_bytes(OTHER.encode())}
            doc["sidecars"] = [*(doc["sidecars"] if ours else []), entry]
            (sdir / records.SOURCE_RECORD).write_bytes(rec.json_bytes(doc))
        return replace(src, dst, *args, **kwargs)

    mp.setattr(os, "replace", replaced)


@pytest.mark.parametrize("ours", [True, False], ids=["with-our-copy", "without-our-copy"])
@pytest.mark.parametrize("job", REUSING)
def test_a_record_two_completions_mixed_is_mended(
    job: str, ours: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    _another_completion_between(rig, monkeypatch, ours=ours)
    rig.run()
    _went_well(rig)
    assert sorted(_copies(rig).values()) == sorted([rig.share.srt.read_bytes(), OTHER.encode()])


@pytest.mark.parametrize("damage", ["a copy changed", "a copy gone", "the probe changed",
                                    "a list without its sum"])
@pytest.mark.parametrize("job", REUSING)
def test_a_run_with_nothing_to_add_is_not_done_over_a_record_that_is_not_whole(
    job: str, damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch, keeps=1)
    files = rig._record["subtitleFiles"]
    del files[1:]                       # the record keeps a copy of each: nothing to add
    sdir = rig.share.source_dir
    name = records.PROBE_FILE if damage == "the probe changed" else COPY
    if damage == "a copy gone":
        (sdir / name).unlink()
    elif damage == "a list without its sum":
        name = records.SOURCE_RECORD
        (sdir / name).write_bytes((sdir / name).read_bytes() + b"\n")
    else:
        (sdir / name).write_bytes(b"changed\n")
    rig.run()
    [error] = rig.catalog.errors
    assert name in error and "not whole" in error, error
    assert rig.catalog.steps[rig.step] == "failed"


@pytest.mark.parametrize("damage", ["the probe changed", "the copy gone", "the copy a folder"])
def test_an_add_is_not_done_over_a_record_that_is_not_whole(
    damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An add reads its subtitle files from the source record."""
    rig = _rig("add-v2", tmp_path, monkeypatch)
    name = records.PROBE_FILE if damage == "the probe changed" else COPY
    if damage == "the probe changed":
        (rig.share.source_dir / name).write_bytes(b"changed\n")
    else:
        rig.share.srt.unlink()
        if damage == "the copy a folder":
            rig.share.srt.mkdir()
    rig.run()
    [error] = rig.catalog.errors
    assert name in error and "not whole" in error, error
    assert rig.catalog.steps[rig.step] == "failed" and rig.broker.stop.waited == []


@pytest.mark.parametrize("number", [errno.EIO, errno.EACCES, errno.EINVAL, errno.ENOENT],
                         ids=lambda n: errno.errorcode[n])
def test_a_whole_add_whose_record_copy_fails_is_failed_and_names_it(
    number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its handover was lost, and a copy in its source record fails by now:
    nothing is done over that record, and the queue goes on."""
    rig = _rig("add-v2", tmp_path, monkeypatch)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()

    def waits(n: int) -> None:
        if n > 100:
            raise Enough

    rig.broker.stop.on_wait = waits
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: number)
        rig.run()
    assert len(rig.broker.stop.waited) == (pk._ALONE_LOOKS if number == errno.EIO else 0)
    [error] = rig.catalog.errors
    assert COPY in error, error
    assert rig.catalog.steps[rig.step] == "failed"


# ----------------------------------------------------------- what is taken out

@pytest.mark.parametrize("job", REUSING)
def test_an_error_after_the_copies_leaves_no_unlisted_copy(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    sdir, replace, fails = rig.share.source_dir, os.replace, [1]

    def replaced(src, dst, *args, **kwargs):
        if Path(dst) == sdir / records.SOURCE_RECORD and fails:
            fails.pop()
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(src))
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replaced)
    rig.run()
    _source_is_whole(sdir)


@pytest.mark.parametrize("why", ["the list can't be read", "the copy is listed",
                                 "other bytes"])
def test_a_copy_is_taken_out_only_where_it_is_sure(why: str, tmp_path: Path) -> None:
    sdir = tmp_path / "s"
    sdir.mkdir()
    copy = sdir / COPY
    copy.write_bytes(b"mine\n")
    listed = [{"file": f"sources/s/{COPY}"}] if why == "the copy is listed" else []
    record = sdir / records.SOURCE_RECORD
    record.write_text("{" if why == "the list can't be read" else json.dumps({"sidecars": listed}))
    digest = rec.sha_bytes(b"not mine\n" if why == "other bytes" else b"mine\n")
    library._take_out(sdir, {COPY: digest})
    assert copy.read_bytes() == b"mine\n"


# ----------------------------------------------- one file that never reads

@pytest.mark.parametrize("job", JOBS)
def test_one_file_that_never_reads_beside_an_original_that_does_fails_the_title(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)

    def waits(n: int) -> None:
        if n > 100:
            raise Enough

    rig.broker.stop.on_wait = waits
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: errno.EIO)
        rig.run()
    assert len(rig.broker.stop.waited) == pk._ALONE_LOOKS
    [error] = rig.catalog.errors
    assert str(rig.share.srt) in error and "10 minutes" in error, error
    assert rig.catalog.steps[rig.step] == "failed" and rig.broker.committed == 1


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_storage_that_is_away_as_a_whole_is_waited_for_without_end(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = [errno.EIO]
    rig.broker.stop.on_wait = lambda n: away.clear() if n == 3 * pk._ALONE_LOOKS else None
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: away[0] if away else None)
        monkeypatch.setattr(pk, "_reads", lambda _path: not away)
        rig.run()
    assert len(rig.broker.stop.waited) == 3 * pk._ALONE_LOOKS
    _went_well(rig)


# -------------------------------------------------------------- the second look

@pytest.mark.parametrize(("number", "pauses"), [
    (errno.EACCES, [30.0]), (errno.EINVAL, [30.0]), (errno.ENOENT, []),
], ids=["denied", "no-wait-mends", "not-there"])
def test_what_no_wait_mends_is_looked_at_again_after_a_while(
    number: int, pauses: list[float], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(pk, "_SECOND_LOOK_SECONDS", 30.0)
    monkeypatch.setattr(pk, "_pause", slept.append)
    path = tmp_path / "a.srt"
    path.write_text("x")
    _looks(monkeypatch, path, lambda: number)
    look = pk._SubtitleFile(path, "eng", "", False)
    if number == errno.ENOENT:
        assert pk._looked_at(look).gone
    else:
        with pytest.raises(pk.PackageError):
            pk._looked_at(look)
    assert slept == pauses


def _noted_pauses(mp: pytest.MonkeyPatch) -> list[float]:
    """The 30 s before a second look are noted, not sat through."""
    slept: list[float] = []
    mp.setattr(pk, "_SECOND_LOOK_SECONDS", 30.0)
    mp.setattr(pk, "_pause", slept.append)
    return slept


def _refused_at(mp: pytest.MonkeyPatch, path: Path, k: int | None, number: int) -> list[int]:
    """The k-th look at `path` — a stat, an lstat or an open for reading — fails,
    every look where k is None; returns the looks there were."""
    looks = [0]

    def look(seen: object) -> None:
        if isinstance(seen, str | os.PathLike) and Path(seen) == path:
            looks[0] += 1
            if k is None or looks[0] == k:
                raise OSError(number, os.strerror(number), str(seen))

    def stat_of(real):
        def looked(seen=".", *args, **kwargs):
            look(seen)
            return real(seen, *args, **kwargs)
        return looked

    opened = io.open

    def read(seen, mode="r", *args, **kwargs):
        if "r" in mode:
            look(seen)
        return opened(seen, mode, *args, **kwargs)

    mp.setattr(os, "stat", stat_of(os.stat))
    mp.setattr(os, "lstat", stat_of(os.lstat))
    mp.setattr(io, "open", read)
    mp.setattr(builtins, "open", read)
    return looks


RECORD_FILES = [records.PROBE_FILE, records.SOURCE_RECORD, library.SUMS]


@pytest.mark.parametrize("number", [errno.EACCES, errno.EINVAL], ids=lambda n: errno.errorcode[n])
@pytest.mark.parametrize("name", RECORD_FILES)
@pytest.mark.parametrize("job", REUSING)
def test_a_record_file_refused_once_is_looked_at_again(
    job: str, name: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whichever of the run's looks at it is the one refused."""
    slept = _noted_pauses(monkeypatch)
    for k in range(1, 100):
        slept.clear()
        with monkeypatch.context() as mp:
            rig = _short(job, tmp_path / str(k), mp, keeps=1)
            with mp.context() as hooks:
                looks = _refused_at(hooks, rig.share.source_dir / name, k, number)
                rig.run()
            if looks[0] < k:
                break
            assert (rig.catalog.errors, slept) == ([], [30.0]), f"look {k}"
            _went_well(rig)
    assert k > 1, "the run never looks at it"


@pytest.mark.parametrize("name", RECORD_FILES)
@pytest.mark.parametrize("job", REUSING)
def test_a_record_file_that_stays_denied_fails_the_step_after_one_more_look(
    job: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept = _noted_pauses(monkeypatch)
    rig = _short(job, tmp_path, monkeypatch, keeps=1)
    with monkeypatch.context() as hooks:
        _refused_at(hooks, rig.share.source_dir / name, None, errno.EACCES)
        rig.run()
    [error] = rig.catalog.errors
    assert "Permission denied" in error and slept == [30.0], error
    assert rig.catalog.steps[rig.step] == "failed" and rig.broker.stop.waited == []


def _mixed_record(sdir: Path) -> tuple[Path, tuple[bytes, bytes]]:
    """A record with one copy whose checksums are over another source.json than
    the one in place, and what a run that wrote that source.json holds of it."""
    sdir.mkdir()
    probe, text = b"{}\n", b"a subtitle file\n"
    entry = {"kind": "subtitle", "file": f"sources/{sdir.name}/{COPY}",
             "sha256": rec.sha_bytes(text)}
    body = rec.json_bytes({"sidecars": [entry]})
    sums, _ = rec.checksums([rec.record_entry(records.SOURCE_RECORD, b"another's\n"),
                             rec.record_entry(records.PROBE_FILE, probe),
                             rec.record_entry(COPY, text)])
    for name, data in ((records.PROBE_FILE, probe), (COPY, text),
                       (records.SOURCE_RECORD, body), (library.SUMS, sums)):
        (sdir / name).write_bytes(data)
    staged = sdir.parent / "staged"
    staged.mkdir()
    return staged, (body, b"ours\n")


@pytest.mark.parametrize("name", RECORD_FILES)
def test_a_record_is_mended_over_a_file_refused_once(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept = _noted_pauses(monkeypatch)
    for k in range(1, 100):
        slept.clear()
        sdir = tmp_path / str(k) / "s"
        sdir.parent.mkdir()
        staged, mine = _mixed_record(sdir)
        with monkeypatch.context() as hooks:
            looks = _refused_at(hooks, sdir / name, k, errno.EACCES)
            library._mend(sdir, staged, mine)
        if looks[0] < k:
            break
        assert library._source_fault(sdir) is None and slept == [30.0], f"look {k}"
    assert k > 1, "it is never looked at"


def test_a_copy_is_taken_out_where_the_list_is_refused_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept = _noted_pauses(monkeypatch)
    sdir = tmp_path / "s"
    sdir.mkdir()
    (sdir / COPY).write_bytes(b"mine\n")
    (sdir / records.SOURCE_RECORD).write_text(json.dumps({"sidecars": []}))
    with monkeypatch.context() as hooks:
        _refused_at(hooks, sdir / records.SOURCE_RECORD, 1, errno.EACCES)
        library._take_out(sdir, {COPY: rec.sha_bytes(b"mine\n")})
    assert not (sdir / COPY).exists() and slept == [30.0]


# -------------------------------------------------- what else holds the record

def test_a_new_record_is_looked_at_after_it_is_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For each of the two jobs that write one: the probe is changed as the folder lands."""
    for job in REUSING:
        with monkeypatch.context() as mp:
            rig = _rig(job, tmp_path / job, mp)
            sdir = rig.share.source_dir
            placed: list[int] = []
            place = library.place

            def placed_then_changed(staged: Path, target: Path, *, sdir=sdir, place=place,
                                    placed=placed) -> bool:
                done = place(staged, target)
                if done and target == sdir:
                    placed.append(1)
                    (sdir / records.PROBE_FILE).write_bytes(b"changed\n")
                return done

            mp.setattr(library, "place", placed_then_changed)
            mp.setattr(library, "_waits", lambda _s: None)
            where = rig.share.original
            rig.run()
            assert placed, job
            [error] = rig.catalog.errors
            assert records.PROBE_FILE in error and "not whole" in error, error
            assert rig.catalog.steps[rig.step] == "failed" and where.is_file(), job


def test_a_record_is_not_mended_while_a_copy_is_missing(tmp_path: Path) -> None:
    sdir = tmp_path / "s"
    staged, mine = _mixed_record(sdir)
    (sdir / COPY).unlink()
    before = (sdir / library.SUMS).read_bytes()
    library._mend(sdir, staged, mine)
    assert (sdir / library.SUMS).read_bytes() == before


def test_a_record_is_not_mended_where_both_lists_are_another_runs(tmp_path: Path) -> None:
    sdir = tmp_path / "s"
    staged, mine = _mixed_record(sdir)
    before = (sdir / library.SUMS).read_bytes()
    library._mend(sdir, staged, (b"ours\n", b"ours\n"))
    assert (sdir / library.SUMS).read_bytes() == before
    library._mend(sdir, staged, mine)                # one of them ours: it is mended
    assert library._source_fault(sdir) is None


def test_a_takein_reported_again_over_a_broken_record_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("takein-v2", tmp_path, monkeypatch)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    (rig.share.source_dir / COPY).unlink()
    monkeypatch.setattr(library, "_waits", lambda _s: None)
    rig.run()
    [error] = rig.catalog.errors
    assert COPY in error and "not whole" in error, error
    assert rig.catalog.steps[rig.step] == "failed"

