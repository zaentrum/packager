"""A subtitle file beside the source that a run does not get at once: one look
that fails, a share that is away for longer, a setting that keeps it from the
packager, a file that is not there, and a source record written without its
copy. No package and no source record goes without it unsaid.

On the rig of test_catalog_away.py, with a subtitle file in the record."""

from __future__ import annotations

import builtins
import copy
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from test_catalog_away import COMPLETE, ITEMS, NEXT_VERSION, STEP, Message, Rig
from test_interrupted import Disk, _a_day_later, _fails, _went_well
from test_interrupted import _rig as _any_rig
from test_library_flow import ITEM, VERSION, _Killed
from test_library_real import _catalogs_part, _validator

from packager import library, records
from packager import libv2_records as rec
from packager import packager as pk
from packager.katalog import ClaimedItem

# Every job that looks at a title's subtitle files.
JOBS = [*ITEMS, "add-v2", "takein-v2"]
# Those whose files are beside the original. An add's are the copies in the
# title's source record: with one gone the record is not whole, and the step
# fails (test_record_never_over.py).
BESIDE = [job for job in JOBS if job != "add-v2"]
COPY = "subtitle-1.en.srt"


def _rig(job: str, tmp_path: Path, mp: pytest.MonkeyPatch) -> Rig:
    """test_interrupted's. For an add the catalog names the copy in the
    title's source record: the original is in its version folder by then."""
    rig = _any_rig(job, tmp_path, mp)
    if job == "add-v2":
        rig.share.srt = rig.share.source_dir / COPY
        rig._record["subtitleFiles"][0]["path"] = str(rig.share.srt)
    return rig


def _said(rig: Rig) -> list[dict]:
    """What the steps are told, but for the reports that they run."""
    said: list[dict] = []
    serve = rig.catalog._serve

    def keep(call: str, path: str, body: dict | None):
        if call == STEP and body is not None:
            said.append(body)
        return serve(call, path, body)

    rig.catalog._serve = keep                      # type: ignore[method-assign]
    return said


def _looks(mp: pytest.MonkeyPatch, path: Path, fails: Callable[[], int | None]) -> None:
    """Every look at `path`, a stat or an open for reading, fails with what
    `fails` says for it, if anything."""
    def look(seen: object) -> None:
        if isinstance(seen, str | os.PathLike) and Path(seen) == path \
                and (number := fails()) is not None:
            raise _fails(number, seen)

    stat, opened = os.stat, io.open

    def looked(seen=".", *args, **kwargs):
        look(seen)
        return stat(seen, *args, **kwargs)

    def read(seen, mode="r", *args, **kwargs):
        if "r" in mode:
            look(seen)
        return opened(seen, mode, *args, **kwargs)

    mp.setattr(os, "stat", looked)
    mp.setattr(io, "open", read)
    mp.setattr(builtins, "open", read)


def _package(rig: Rig) -> tuple[Path, dict]:
    """The folder the job's package is in, and what describes it."""
    root = rig.share.version_dir if rig.v2 else pk._item_root(ITEM, "movie")
    listed = root / ("package.json" if rig.v2 else "manifest.json")
    return root, json.loads(listed.read_text())


def _source_is_whole(folder: Path) -> list[str]:
    """The source record's files, each listed by its checksums with its own
    digest, and its sidecars each there."""
    sums = {name: digest for digest, name in
            (line.split("  ", 1) for line in (folder / library.SUMS).read_text().splitlines())}
    there = sorted(p.name for p in folder.iterdir() if p.name != library.SUMS)
    assert sorted(sums) == there
    for name, digest in sums.items():
        assert hashlib.sha256((folder / name).read_bytes()).hexdigest() == digest, name
    doc = json.loads((folder / records.SOURCE_RECORD).read_text())
    named = sorted(e["file"].rsplit("/", 1)[1] for e in doc["sidecars"])
    assert named == sorted(set(there) - {records.SOURCE_RECORD, records.PROBE_FILE})
    return named


def _has_the_subtitle(rig: Rig) -> None:
    """In the package, and on the library layout in the source record, which
    the package's subtitle names."""
    if not rig.takein:
        root, listed = _package(rig)
        [sub] = listed["subtitles"]
        assert (root / sub["path"]).read_text().endswith("Hello.\n")
        if rig.v2:
            assert sub["fromSidecar"].endswith(f"/{COPY}")
    if rig.v2:
        assert _source_is_whole(rig.share.source_dir) == [COPY]
        assert (rig.share.source_dir / COPY).read_bytes() == rig.share.srt.read_bytes()


# ------------------------------------------------------------- one missed look

@pytest.mark.parametrize("number", [errno.ENOENT, errno.ESTALE, errno.EIO],
                         ids=["gone", "stale", "io"])
@pytest.mark.parametrize("job", JOBS)
def test_one_missed_look_at_a_subtitle_file_loses_nothing(
    job: str, number: int, tmp_path: Path,
) -> None:
    def run(at: int) -> int:
        folder = tmp_path / str(at)
        with pytest.MonkeyPatch.context() as mp:
            rig = _rig(job, folder, mp)
            looks: list[int] = []

            def fails() -> int | None:
                looks.append(1)
                return number if len(looks) == at else None

            with pytest.MonkeyPatch.context() as hooks:
                _looks(hooks, rig.share.srt, fails)
                rig.run()
            _went_well(rig)
            _has_the_subtitle(rig)
        shutil.rmtree(folder)
        return len(looks)

    looked = run(0)
    assert looked                             # the hook sees the looks a run takes
    for at in range(1, looked + 1):
        run(at)


# --------------------------------------------------- one that can't be read

@pytest.mark.parametrize("number", [errno.ESTALE, errno.EIO, errno.ETIMEDOUT, errno.EHOSTDOWN],
                         ids=["stale", "io", "timed-out", "host-down"])
@pytest.mark.parametrize("job", JOBS)
def test_a_subtitle_file_that_cannot_be_read_is_waited_for(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    away = [number]
    # Longer than the packager takes a run up again for a share gone for a moment.
    rig.broker.stop.on_wait = lambda waits: away.clear() if waits == 6 else None
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: away[0] if away else None)
        logs = rig.run()
    assert len(rig.broker.stop.waited) == 6
    _went_well(rig)
    _has_the_subtitle(rig)
    assert rig.binaries.builds == (0 if rig.takein else 1)      # nothing built without it
    assert rig.share.srt.name in next(e["reason"] for e in logs
                                      if e["event"] == "packager.not_ready")


@pytest.mark.parametrize("job", JOBS)
def test_a_subtitle_file_that_fails_every_run_fails_its_title_in_the_end(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each look in a wait finds it readable, and each run does not."""
    rig = _rig(job, tmp_path, monkeypatch)
    looks: list[int] = []

    def fails() -> int | None:
        looks.append(len(rig.broker.stop.waited))
        # The first look after a pause is the wait's own: two stats read it.
        new = [n for n in looks if n == looks[-1]]
        return None if looks[-1] and len(new) <= 2 else errno.EIO

    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, fails)
        rig.run()
    assert len(rig.broker.stop.waited) == 3 and rig.broker.committed == 1
    [error] = rig.catalog.errors
    assert "a subtitle file can't be read" in error and rig.share.srt.name in error
    assert rig.catalog.steps[rig.step] == "failed"


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM], ids=["denied", "not-permitted"])
@pytest.mark.parametrize("job", JOBS)
def test_a_subtitle_file_the_packager_may_not_read_fails_the_step(
    job: str, number: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, lambda: number)
        rig.run()
    # No wait: nothing mends a setting by itself, and the next title goes on.
    assert rig.broker.stop.waited == [] and rig.broker.committed == 1
    [error] = rig.catalog.errors
    assert error == f"a subtitle file can't be read: {os.strerror(number)}: {rig.share.srt}"
    assert rig.catalog.steps[rig.step] == "failed"
    assert not rig.package_whole() and rig.binaries.builds == 0
    assert rig.takein or rig.inbox.is_dir()
    # Mended, and asked for again: whole.
    rig.catalog.errors.clear()
    rig.broker.messages.append(Message(rig.event(status="retry"), len(rig.broker.messages)))
    rig.run()
    assert rig.catalog.errors == [] and rig.catalog.steps[rig.step] == "done"
    _has_the_subtitle(rig)


@pytest.mark.parametrize("job", JOBS)
def test_a_subtitle_file_denied_for_one_look_is_looked_at_again(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    looks: list[int] = []

    def fails() -> int | None:
        looks.append(1)
        return errno.EACCES if len(looks) == 1 else None

    with monkeypatch.context() as hooks:
        _looks(hooks, rig.share.srt, fails)
        rig.run()
    _went_well(rig)
    _has_the_subtitle(rig)


# --------------------------------------------------------- one that is not there

@pytest.mark.parametrize("job", BESIDE)
def test_a_subtitle_file_that_is_not_there_is_named_in_the_steps_details(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    rig.share.srt.unlink()
    rig.run()
    assert rig.broker.stop.waited == []
    _went_well(rig)
    assert said[-1]["status"] == "done"
    assert said[-1]["details"].endswith(f" subs_missing={rig.share.srt.name}"), said[-1]["details"]
    if not rig.takein:
        assert _package(rig)[1]["subtitles"] == []


@pytest.mark.parametrize("dies", [(STEP, "before"), (COMPLETE, "after"), (COMPLETE, "before")],
                         ids=["before-the-step", "once-recorded", "before-the-handover"])
@pytest.mark.parametrize("job", BESIDE)
def test_a_run_ended_after_a_restart_still_names_the_file(
    job: str, dies: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    rig.share.srt.unlink()
    rig.catalog.dies = dies
    rig.dies()
    rig.run()
    assert rig.catalog.steps[rig.step] == "done" and rig.catalog.errors == []
    assert said[-1]["details"].endswith(f" subs_missing={rig.share.srt.name}"), said[-1]["details"]


@pytest.mark.parametrize("job", JOBS)
def test_a_done_step_names_no_file_that_was_there(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)
    rig.run()
    _went_well(rig)
    assert "subs_missing" not in said[-1]["details"]


@pytest.mark.parametrize("job", JOBS)
def test_a_file_that_is_no_subtitle_is_left_out_as_before(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    said = _said(rig)

    def fails(label: str, _args: list[str]) -> None:
        if label.startswith("subtitle file"):
            raise pk.PackageError("Invalid data found when processing input")

    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", fails)
    rig.run()
    assert rig.broker.stop.waited == []
    _went_well(rig)
    assert "subs_missing" not in said[-1]["details"]
    if not rig.takein:
        assert _package(rig)[1]["subtitles"] == []


def test_a_file_too_large_to_be_one_is_left_out_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig("item-v2", tmp_path, monkeypatch)
    monkeypatch.setattr(pk, "_SUBTITLE_FILE_MAX_BYTES", 8)
    rig.run()
    assert rig.broker.stop.waited == []
    _went_well(rig)
    assert _package(rig)[1]["subtitles"] == []
    assert _source_is_whole(rig.share.source_dir) == []


@pytest.mark.parametrize("job", ["item-v1", "item-v2"])
def test_a_subtitle_that_cannot_be_written_is_not_left_out(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)

    def fails(label: str, _args: list[str]) -> None:
        if label.startswith("subtitle file"):
            raise _fails(errno.EIO, "subtitle-file-0.srt")

    monkeypatch.setattr(pk, "_run_ffmpeg_capturing", fails)
    rig.run()
    [error] = rig.catalog.errors
    assert os.strerror(errno.EIO) in error and not rig.package_whole()


# ------------------------------------------- a source record without its copy

GERMAN = "Sintel (2010).de.srt"


def _without_a_copy(rig: Rig, *, keeps: int = 0) -> None:
    """The title's source record in place, written without the copy of its
    subtitle files — but for the first `keeps` of them — as a run that missed
    one left it."""
    record = rig.share.record()
    record["subtitleFiles"] = record["subtitleFiles"][:keeps]
    item = ClaimedItem.from_json(record)
    rig.share.source_dir.parent.mkdir(parents=True)
    library._stage_source(rig.share.source_dir, item, item.library,
                          records.probe_original(rig.share.original),
                          rec.qh1(str(rig.share.original)), library.utc_now())


def _short(job: str, tmp_path: Path, mp: pytest.MonkeyPatch, *, keeps: int = 0) -> Rig:
    """A rig whose run reuses a source record without a copy of its subtitle
    files (but the first `keeps`)."""
    rig = _rig(job, tmp_path, mp)
    _second_language(rig, keeps)
    _without_a_copy(rig, keeps=keeps)
    return rig


def _second_language(rig: Rig, keeps: int) -> None:
    if keeps:
        srt = rig.share.srt.with_name(GERMAN)
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHallo.\n")
        files = rig._record["subtitleFiles"]
        files.append({"id": "b2", "path": str(srt), "language": "ger", "label": "Deutsch"})
        real = rig.share.record

        def record(**fields) -> dict:
            body = real(**fields)
            body["subtitleFiles"] = copy.deepcopy(files)
            return body

        rig.share.record = record                  # type: ignore[method-assign]


# The jobs that reuse a source record while the original is where it arrived,
# its subtitle files beside it.
REUSING = ["item-v2", "takein-v2"]


@pytest.mark.parametrize("keeps", [0, 1], ids=["no-copy", "one-of-two"])
@pytest.mark.parametrize("job", REUSING)
def test_a_source_record_without_a_copy_is_completed(
    job: str, keeps: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch, keeps=keeps)
    folder = rig.share.source_dir
    want = sorted([COPY] if not keeps else [COPY, "subtitle-2.de.srt"])
    before = json.loads((folder / records.SOURCE_RECORD).read_text())
    assert len(before["sidecars"]) == keeps
    handovers: list[dict] = []
    keep = rig.catalog._package

    def package(body: dict) -> None:
        handovers.append(body)
        keep(body)

    rig.catalog._package = package                 # type: ignore[method-assign]
    rig.run()
    _went_well(rig)
    assert _source_is_whole(folder) == want
    assert (folder / COPY).read_bytes() == rig.share.srt.read_bytes()
    doc = json.loads((folder / records.SOURCE_RECORD).read_text())
    # What the record said before is as it was; only the copies are added.
    assert {k: v for k, v in doc.items() if k != "sidecars"} \
        == {k: v for k, v in before.items() if k != "sidecars"}
    assert doc["sidecars"][:keeps] == before["sidecars"]
    if not rig.takein:
        subtitles = _package(rig)[1]["subtitles"]
        assert sorted(s["fromSidecar"].rsplit("/", 1)[1] for s in subtitles) == want
        assert len(handovers[-1]["sidecars"]) == len(want)
    # And the tree as the schemas repository's validator reads it, where
    # there is one.
    if (validator := _validator(False)) is not None:
        _catalogs_part(rig.share.item_dir, title="Sintel")
        out = subprocess.run([*validator, "--check-checksums", str(rig.share.lib)],
                             capture_output=True, text=True)
        assert out.returncode == 0, out.stdout + out.stderr


def test_a_subtitle_attached_to_a_version_is_not_copied_into_the_source_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It did not come with the original: the next version is made from it,
    and the source record stays."""
    rig = _rig("item-v2", tmp_path, monkeypatch)
    rig.run()
    _went_well(rig)
    attached = rig.share.version_dir / "subs" / "attached.srt"
    attached.write_text("1\n00:00:01,000 --> 00:00:02,000\nAdded later.\n")
    rig._record["subtitleFiles"] = [
        {"id": "a1", "path": str(rig.share.source_dir / COPY), "language": "eng"},
        {"id": "b2", "path": str(attached), "language": "ger"}]
    before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in rig.share.source_dir.iterdir()}
    rig.catalog.steps.update(package="pending", transcode="not_applicable")
    rig.broker.messages.append(Message(rig.event(eventId="e2"), 1))
    rig.run()
    assert rig.catalog.errors == []
    assert rig.catalog.versions == {VERSION: "complete", NEXT_VERSION: "complete"}
    listed = json.loads((rig.share.item_dir / "versions" / NEXT_VERSION / "package.json")
                        .read_text())
    assert len(listed["subtitles"]) == 2
    assert {p.name: (p.stat().st_ino, p.read_bytes())
            for p in rig.share.source_dir.iterdir()} == before


@pytest.mark.parametrize("job", [*REUSING, "add-v2"])
def test_a_whole_source_record_is_left_as_it_is(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _rig(job, tmp_path, monkeypatch)
    if job != "add-v2":
        item = ClaimedItem.from_json(rig.share.record())
        rig.share.source_dir.parent.mkdir(parents=True)
        library._stage_source(rig.share.source_dir, item, item.library,
                              records.probe_original(rig.share.original),
                              rec.qh1(str(rig.share.original)), library.utc_now())
    before = {p.name: (p.stat().st_ino, p.read_bytes()) for p in rig.share.source_dir.iterdir()}
    rig.run()
    _went_well(rig)
    assert {p.name: (p.stat().st_ino, p.read_bytes())
            for p in rig.share.source_dir.iterdir()} == before


@pytest.mark.parametrize("job", REUSING)
def test_a_completion_killed_anywhere_is_done_again(job: str, tmp_path: Path) -> None:
    def run(at: int) -> int:
        folder = tmp_path / str(at)
        with pytest.MonkeyPatch.context() as mp:
            rig = _short(job, folder, mp)
            with pytest.MonkeyPatch.context() as hooks:
                disk = Disk(hooks, at)
                disk.hit = disk.kill
                try:
                    rig.run()
                except _Killed:
                    pass
            _a_day_later(rig)
            rig.broker.messages.append(Message(rig.event(), len(rig.broker.messages)))
            rig.run()
            assert rig.catalog.errors == [] and rig.catalog.steps[rig.step] == "done", at
            assert _source_is_whole(rig.share.source_dir) == [COPY], at
        shutil.rmtree(folder)
        return disk.n

    for at in range(1, run(0) + 1):
        run(at)


@pytest.mark.parametrize("job", REUSING)
def test_a_source_record_that_fails_its_checksums_is_not_completed(
    job: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _short(job, tmp_path, monkeypatch)
    record = rig.share.source_dir / records.SOURCE_RECORD
    record.write_text(record.read_text().replace('"takenBy": "packager"', '"takenBy": "other"'))
    before = {p.name: p.read_bytes() for p in rig.share.source_dir.iterdir()}
    rig.run()
    [error] = rig.catalog.errors
    assert "checksums" in error and rig.catalog.steps[rig.step] == "failed"
    assert {p.name: p.read_bytes() for p in rig.share.source_dir.iterdir()} == before
