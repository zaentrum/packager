"""A source record that two runs write at once, a subtitle file no wait can
give, a version that is whole already, and a folder that may not be made.

On the rig of test_catalog_away.py."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest
from test_catalog_away import COMPLETE, Rig
from test_interrupted import _went_well
from test_placing import _another_run
from test_subtitle_files_away import (
    BESIDE,
    COPY,
    JOBS,
    REUSING,
    _looks,
    _package,
    _rig,
    _said,
    _short,
    _source_is_whole,
)

from packager import library, machine, records
from packager import libv2_records as rec
from packager import packager as pk
from packager.katalog import ClaimedItem

OTHER = "1\n00:00:05,000 --> 00:00:06,000\nOther.\n"


def _other_file(rig: Rig) -> Path:
    path = rig.share.srt.with_name("other.en.srt")
    path.write_text(OTHER)
    return path


def _complete_with(rig: Rig, folder: Path, path: Path) -> None:
    """Another run's completion of the record with the file at `path`."""
    item = ClaimedItem.from_json(rig.share.record())
    folder.mkdir()
    looked = pk._looked_at(pk._SubtitleFile(path, "eng", "", False))
    source = library._completion(folder / "source", item.library, [looked])
    library._source_into_the_record(item, item.library, folder, source)


def _copies(rig: Rig) -> dict[str, bytes]:
    return {name: (rig.share.source_dir / name).read_bytes()
            for name in _source_is_whole(rig.share.source_dir)}


def _has_both(rig: Rig, other: Path) -> None:
    """The step done; the record whole, with a copy of each file; and the
    package's subtitle naming the copy of its own."""
    assert rig.catalog.errors == [] and rig.catalog.steps[rig.step] == "done"
    copies = _copies(rig)
    assert sorted(copies.values()) == sorted([rig.share.srt.read_bytes(), other.read_bytes()])
    if not rig.takein:
        [sub] = _package(rig)[1]["subtitles"]
        assert copies[sub["fromSidecar"].rsplit("/", 1)[1]] == rig.share.srt.read_bytes()


# ------------------------------------------------------- two that write at once

@pytest.mark.parametrize("sees", ["another file", "the same file"])
@pytest.mark.parametrize("job", REUSING)
def test_a_record_another_run_completes_before_the_renames_is_read_again(
    job: str, sees: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    other = _other_file(rig)
    real = library._source_into_the_record
    done: list[int] = []

    def into(*args) -> None:
        if not done:
            done.append(1)
            monkeypatch.setattr(library, "_source_into_the_record", real)
            _complete_with(rig, tmp_path / "second",
                           other if sees == "another file" else rig.share.srt)
        real(*args)

    monkeypatch.setattr(library, "_source_into_the_record", into)
    rig.run()
    if sees == "another file":
        _has_both(rig, other)
    else:
        _went_well(rig)
        assert _source_is_whole(rig.share.source_dir) == [COPY]


@pytest.mark.parametrize("before", ["its bytes are taken", "its checksums are read"])
@pytest.mark.parametrize("job", REUSING)
def test_a_record_another_run_completes_while_it_is_read_is_read_again(
    job: str, before: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    other = _other_file(rig)
    as_it_is, read_sums = library._as_it_is, rec.read_sums
    done: list[int] = []

    def second() -> None:
        if not done:
            done.append(1)
            _complete_with(rig, tmp_path / "second", other)

    def taken(sdir: Path):
        second()
        return as_it_is(sdir)

    def sums(path: str):
        if path == str(rig.share.source_dir / library.SUMS):
            second()
        return read_sums(path)

    if before == "its bytes are taken":
        monkeypatch.setattr(library, "_as_it_is", taken)
    else:
        monkeypatch.setattr(rec, "read_sums", sums)
    rig.run()
    assert done
    _has_both(rig, other)


@pytest.mark.parametrize("when", ["after the copy", "before the checksums", "after the checksums"])
@pytest.mark.parametrize("job", REUSING)
def test_a_record_another_run_completes_between_the_renames_ends_whole(
    job: str, when: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    other = _other_file(rig)
    sdir = rig.share.source_dir
    place, replace = library._place_new, os.replace
    done: list[int] = []

    def second() -> None:
        if not done:
            done.append(1)
            _complete_with(rig, tmp_path / "second", other)

    def placed(src: Path, dst: Path) -> bool:
        put = place(src, dst)
        if when == "after the copy" and dst == sdir / COPY:
            second()
        return put

    def replaced(src, dst, *args, **kwargs):
        if when == "before the checksums" and Path(dst) == sdir / library.SUMS:
            second()
        replace(src, dst, *args, **kwargs)
        if when == "after the checksums" and Path(dst) == sdir / library.SUMS:
            second()

    monkeypatch.setattr(library, "_place_new", placed)
    monkeypatch.setattr(os, "replace", replaced)
    rig.run()
    assert done
    _has_both(rig, other)


@pytest.mark.parametrize("at", ["before its renames", "after its copy"])
@pytest.mark.parametrize("job", REUSING)
def test_two_runs_of_one_version_leave_the_record_whole(
    job: str, at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole second run, which was told of another file alone. It takes the
    first one's staging folder, so the first one ends there: the record holds
    what the second one listed, and no copy besides."""
    rig = _short(job, tmp_path, monkeypatch)
    srt = rig.share.srt
    other = _other_file(rig)
    files = rig._record["subtitleFiles"]
    real, place = library._source_into_the_record, library._place_new
    done: list[int] = []
    # The second run goes on past the first one's lock, as on a share that
    # keeps it from nobody.
    monkeypatch.setattr(library, "_LOCK_SECONDS", 0)

    def second() -> None:
        if not done:
            done.append(1)
            first = files[0]["path"]
            files[0]["path"] = str(other)
            _another_run(rig)
            files[0]["path"] = first

    def into(*args) -> None:
        second()
        real(*args)

    def placed(src: Path, dst: Path) -> bool:
        put = place(src, dst)
        if dst == rig.share.source_dir / COPY:
            second()
        return put

    if at == "before its renames":
        monkeypatch.setattr(library, "_source_into_the_record", into)
    else:
        monkeypatch.setattr(library, "_place_new", placed)
    rig.run()
    assert done and rig.catalog.steps[rig.step] == "done", rig.catalog.errors
    assert list(_copies(rig).values()) == [other.read_bytes()]
    assert srt.is_file()


@pytest.mark.parametrize("job", ["item-v2", "takein-v2"])
def test_a_source_another_run_records_first_is_completed(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    other = _other_file(rig)
    real = library.place
    done: list[int] = []

    def place(staged: Path, target: Path) -> bool:
        if target == rig.share.source_dir and not done:
            done.append(1)
            record = rig.share.record()
            record["subtitleFiles"] = [{"path": str(other), "language": "eng"}]
            item = ClaimedItem.from_json(record)
            target.parent.mkdir(parents=True, exist_ok=True)
            library._stage_source(target, item, item.library,
                                  records.probe_original(rig.share.original),
                                  rec.qh1(str(rig.share.original)), library.utc_now())
        return real(staged, target)

    monkeypatch.setattr(library, "place", place)
    rig.run()
    assert done
    _has_both(rig, other)


@pytest.mark.parametrize("job", ["item-v2", "takein-v2"])
def test_a_version_folder_placed_meanwhile_gets_no_original_moved(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another run's version folder may hold the original by then: this run's
    is not even moved."""
    rig = _rig(job, tmp_path, monkeypatch)
    real = library._source_into_the_record
    moved: list[tuple] = []

    def into(*args) -> None:
        real(*args)
        rig.share.version_dir.mkdir(parents=True)

    monkeypatch.setattr(library, "_source_into_the_record", into)
    monkeypatch.setattr(library, "move_original_in", lambda *args: moved.append(args))
    rig.run()
    assert rig.share.version_dir.is_dir()
    assert moved == [] and rig.share.original.is_file()


@pytest.mark.parametrize("job", REUSING)
def test_a_record_that_keeps_changing_fails_the_step_in_the_end(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    tries: list[int] = []

    def into(*_args) -> None:
        tries.append(1)
        raise library._Moved("sources/x changed while it was completed")

    monkeypatch.setattr(library, "_source_into_the_record", into)
    rig.run()
    assert len(tries) == 4 and rig.broker.stop.waited == []
    [error] = rig.catalog.errors
    assert "changed while it was completed" in error and rig.catalog.steps[rig.step] == "failed"
    assert rig.share.original.is_file() and not rig.share.version_dir.exists()


# --------------------------------------------- what is in the record's folder

def _folder(rig: Rig) -> dict[str, bytes | None]:
    return {p.name: p.read_bytes() if p.is_file() else None
            for p in rig.share.source_dir.iterdir()}


@pytest.mark.parametrize("what", ["a file", "a folder"])
@pytest.mark.parametrize("job", REUSING)
def test_a_name_that_is_taken_is_left_and_the_next_one_used(
    job: str, what: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    taken = rig.share.source_dir / COPY
    taken.write_text(OTHER) if what == "a file" else taken.mkdir()
    rig.run()
    _went_well(rig)
    assert taken.read_text() == OTHER if what == "a file" else taken.is_dir()
    doc = json.loads((rig.share.source_dir / records.SOURCE_RECORD).read_text())
    [entry] = doc["sidecars"]
    name = entry["file"].rsplit("/", 1)[1]
    assert name == "subtitle-2.en.srt"
    assert (rig.share.source_dir / name).read_bytes() == rig.share.srt.read_bytes()


@pytest.mark.parametrize("job", REUSING)
def test_a_name_taken_while_the_record_is_completed_is_left_too(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    completion = library._completion
    done: list[int] = []

    def read(*args):
        source = completion(*args)
        if not done:
            done.append(1)
            (rig.share.source_dir / COPY).write_text(OTHER)
        return source

    monkeypatch.setattr(library, "_completion", read)
    rig.run()
    _went_well(rig)
    assert (rig.share.source_dir / COPY).read_text() == OTHER
    doc = json.loads((rig.share.source_dir / records.SOURCE_RECORD).read_text())
    assert [e["file"].rsplit("/", 1)[1] for e in doc["sidecars"]] == ["subtitle-2.en.srt"]


@pytest.mark.parametrize("damage", ["a copy changed", "a copy gone", "the probe changed"])
@pytest.mark.parametrize("job", REUSING)
def test_a_record_with_a_damaged_file_is_not_completed(
    job: str, damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch, keeps=1)
    name = records.PROBE_FILE if damage == "the probe changed" else COPY
    victim = rig.share.source_dir / name
    victim.unlink() if damage == "a copy gone" else victim.write_text("damaged\n")
    before = _folder(rig)
    rig.run()
    [error] = rig.catalog.errors
    assert f"holds {name}" in error and rig.catalog.steps[rig.step] == "failed"
    assert _folder(rig) == before


@pytest.mark.parametrize("job", REUSING)
def test_a_cut_short_completion_over_a_copy_with_other_bytes_is_not_finished(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run died once it had written source.json and before the checksums."""
    rig = _short(job, tmp_path, monkeypatch)
    sums = (rig.share.source_dir / library.SUMS).read_bytes()
    _complete_with(rig, tmp_path / "died", rig.share.srt)
    (rig.share.source_dir / library.SUMS).write_bytes(sums)
    (rig.share.source_dir / COPY).write_text("damaged\n")
    before = _folder(rig)
    rig.run()
    [error] = rig.catalog.errors
    assert f"holds {COPY} with other bytes" in error and rig.catalog.steps[rig.step] == "failed"
    assert _folder(rig) == before


@pytest.mark.parametrize("job", BESIDE)
def test_a_folder_named_like_a_subtitle_is_left_out(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    rig.share.srt.unlink()
    rig.share.srt.mkdir()
    rig.run()
    assert rig.broker.stop.waited == [] and rig.catalog.errors == []
    assert rig.catalog.steps[rig.step] == "done"
    if not rig.takein:
        assert _package(rig)[1]["subtitles"] == []


# --------------------------------------------- a file no wait gives the run

LASTING = [errno.EINVAL, errno.EILSEQ, errno.EOVERFLOW, errno.EBADMSG, errno.ENOTSUP]


@pytest.mark.parametrize("number", LASTING, ids=lambda n: errno.errorcode[n])
@pytest.mark.parametrize("job", JOBS)
def test_an_error_no_wait_mends_fails_the_title_and_names_the_file(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: number)
        rig.run()
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    [error] = rig.catalog.errors
    assert error == f"a subtitle file can't be read: {os.strerror(number)}: {rig.share.srt}"
    assert rig.catalog.steps[rig.step] == "failed" and not rig.package_whole()


@pytest.mark.parametrize("job", JOBS)
def test_an_error_no_wait_mends_is_looked_at_twice(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    looks: list[int] = []

    def fails() -> int | None:
        looks.append(1)
        return errno.EINVAL if len(looks) == 1 else None

    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, fails)
        rig.run()
    _went_well(rig)


@pytest.mark.parametrize("job", JOBS)
def test_a_wait_ends_where_the_error_becomes_one_no_wait_mends(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    now = [errno.EIO]
    rig.broker.stop.on_wait = lambda waits: now.__setitem__(0, errno.EINVAL) if waits == 4 else None
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: now[0])
        rig.run()
    assert len(rig.broker.stop.waited) == 4
    assert rig.catalog.steps[rig.step] == "failed"


@pytest.mark.parametrize("job", BESIDE)
def test_a_file_removed_while_it_is_waited_for_is_named(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    now = [errno.EIO]
    rig.broker.stop.on_wait = lambda waits: now.__setitem__(0, errno.ENOENT) if waits == 4 else None
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: now[0])
        rig.run()
    assert len(rig.broker.stop.waited) == 4 and rig.catalog.errors == []
    assert said[-1]["details"].endswith(f" subs_missing={rig.share.srt.name}")


# ----------------------------------------------- a version that is whole

@pytest.mark.parametrize("number", [errno.EIO, errno.EACCES, errno.EINVAL, errno.ENOENT],
                         ids=lambda n: errno.errorcode[n])
@pytest.mark.parametrize("job", ["item-v2", "takein-v2"])
def test_a_whole_version_needs_no_subtitle_file(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its handover was lost, and the file it was made from fails by now."""
    rig = _rig(job, tmp_path, monkeypatch)
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    srt = Path(rig.record(rig.catalog)["subtitleFiles"][0]["path"])
    with monkeypatch.context() as hooks:
        _looks(hooks, srt, lambda: number)
        rig.run()
    assert rig.broker.stop.waited == [] and rig.catalog.errors == []
    assert rig.catalog.steps[rig.step] == "done"


@pytest.mark.parametrize("job", ["item-v2", "add-v2"])
def test_a_whole_version_reported_again_still_maps_its_subtitle(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    handovers: list[dict] = []
    keep = rig.catalog._package

    def package(body: dict) -> None:
        handovers.append(body)
        keep(body)

    rig.catalog._package = package                 # type: ignore[method-assign]
    rig.catalog.dies = (COMPLETE, "before")
    rig.dies()
    rig.run()
    assert rig.catalog.steps[rig.step] == "done"
    [sidecar] = handovers[-1]["sidecars"]
    assert sidecar["rendition"] == "sub0"


# ------------------------------------------------- a folder that may not be made

@pytest.mark.parametrize("at", ["f0", "item"])
def test_a_folder_that_may_not_be_made_is_named_with_its_whole_path(
    at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = tmp_path / "katalog" / ".work" / "staging" / "v1"
    held.mkdir(parents=True)
    folder = tmp_path / "katalog" / "movies" / "f0" / "item"
    mkdir = os.mkdir

    def denied(name, *args, **kwargs):
        if str(name) == at and "dir_fd" in kwargs:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), name)
        return mkdir(name, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", denied)
    with pytest.raises(PermissionError) as raised:
        machine.make_beside(held, folder)
    whole = folder.parent if at == "f0" else folder
    assert raised.value.filename == str(whole) and str(whole) in str(raised.value)
