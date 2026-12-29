"""The library v2 tree (contract platform-library/1): where and how the
packager writes its records when a worker record carries a `library`
block (katalog.ItemLibrary, katalog.ExtraLibrary). Without one it
packages into the package store, as always (packager.package_item).

The packager writes three kinds of folder into a title's record, each
once, each built in the work tree's staging folder and renamed into
place in one step, so a reader sees all of it or nothing:

    <itemDir>/sources/<sourceId>/   source.json  ffprobe.json  <sidecar copies>
                                    checksums.sha256 (written last)
    <itemDir>/versions/<versionId>/ version.json  original.<ext>
                                    hls/  subs/  trickplay/
                                    checksums.sha256  package.json  .complete
    <itemDir>/extras/<extraId>/     extra.json  hls/  subs/
                                    checksums.sha256  package.json  .complete

A version folder is the one place its media lives: its original, the
package made from it, or both. What a run writes there is its worker
record's build mode (katalog.BUILD_MODES): `establish` a version with its
package and its original, which is renamed into the staged folder last,
under the name the record gives it, before that folder is renamed into
place; `takein` a version with its original and no package, and so no
chain (take_in); `add` the package of a version that holds only its
original, built in staging and renamed into the version folder, its chain
last; `repackage` — and a record without a mode — a version with a
package and no original, which stays where it is.

A version folder's subs/ may also hold subtitles the catalog attached to
the version once it was taken in or packaged, each named by its bytes,
subs/attached-<sha256>.<lang>[.forced][.sdh].vtt (the record logic's
attached_subtitle): no record names one and no chain lists one, and the
packager never moves or removes one. An add puts its package's subtitles
in beside them, one by one, never over a file of the same name.

A package closes one chain, bottom up: checksums.sha256 lists the record
(version.json, extra.json) and every package file, package.json holds the
checksums file's hash, and .complete holds `sha256:<hex of package.json>`.
The chain never lists an original: its fixity is its source record's.
What the records say, and the chain's bytes, are the vendored record
logic's (records.py, libv2_records.py); this module writes them in that
order, and renames. Every path and name comes from the worker record: the
packager never works one out. The catalog writes everything else in the
title's folder (item.json, metadata.json, events/).

Staging: `<stagingDir>/` holds the run's sentinel `.packaging`
({startedAt, pid, host}, what it works from: {mode, sourceId,
handoff}, and, once built, {missing}: the listed renditions the package
lacks; an add's on one of several storages also {flushed}, once its package
is on the disk) beside what it builds, `source/` and `version/`
for an item, `extra/` for an extra, so the sentinel never enters the
record. A run starts by removing what an earlier run of the same version
left there. The startup sweep removes entries of runs that started more
than a day ago (sweep_staging), and walks nothing else. Before a run
renames the original into `version/`, it notes where the original came
from (`.original`, beside the sentinel); a run that fails puts it back
there, and so does the next run of its version, or the sweep, for one
that died. A staging folder that holds an original is never removed.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import socket
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from . import libv2_records as rec
from . import mounts, reasons, records, storage
from .katalog import (
    _UUID,
    ADD,
    ESTABLISH,
    TAKEIN,
    ClaimedExtra,
    ClaimedItem,
    ExtraLibrary,
    ItemLibrary,
)
from .machine import NotReady, make_below, make_beside, make_folder, note_room
from .names import NameFault
from .packager import (
    _DENIED,
    _NO_WAIT_MENDS,
    SENTINEL,
    STALE_STAGING_SECONDS,
    PackageError,
    PackageOptions,
    StereoLoudness,
    TitleGone,
    _blame,
    _looked_at,
    _looked_twice,
    _one_file,
    _read_subtitle,
    _remove,
    _rmtree,
    _started_before,
    _subdirs,
    _subtitle_files,
    _SubtitleFile,
    _verify_staged,
    build_package,
    lacking,
)
from .renditions import (
    CONTRACT_FILE,
    PREPARED_FILE,
    REENCODE,
    OtherFileError,
    PackageInputs,
    resolve_inputs,
)

log = structlog.get_logger(__name__)

# The owner's decision for every package of the v2 tree: its video is
# HEVC, the original's copied or one HEVC encode of it. A v0 in another
# codec fails the run; a lower rung in another is left out.
HEVC_ONLY = ("hevc",)

SUMS = rec.SUMS
COMPLETE = ".complete"
PACKAGE_RECORD = "package.json"
VERSION_RECORD = "version.json"
EXTRA_RECORD = "extra.json"
# A package's chain, in the order it is written: .complete last.
CHAIN = (SUMS, PACKAGE_RECORD, COMPLETE)
# The note a run leaves in its staging folder before it renames the
# original into the staged version folder: {from, to}.
ORIGINAL_NOTE = ".original"
# The files a staged version folder holds beside its package's folders,
# but for an original.
_RECORDS = frozenset({VERSION_RECORD, *CHAIN})
# A package's subtitle folder, where the catalog also puts the subtitles it
# attaches to a version.
SUBS = "subs"


def utc_now() -> str:
    """Now, as every record writes a moment: RFC 3339, upper-case T and Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def copy_new(src: Path, dst: Path) -> None:
    """Copy src's bytes to dst, a file of its own: never a link, never
    over another file, its mode the writer's (the umask), not src's."""
    with open(src, "rb") as fin, open(dst, "xb") as fout:
        shutil.copyfileobj(fin, fout, 1 << 20)


# ---------------------------------------------------------------- staging

def open_staging(staging_dir: Path, run: dict[str, Any] | None = None) -> None:
    """The run's staging folder, empty but for its sentinel: what an
    earlier run of the same version left there goes first (one run per
    version at a time, as an item's events share a Kafka partition), an
    original it left in it back where it came from before anything else
    (releasable). `run` is what the run works from, which its sentinel keeps
    (run_of). Raises PackageError, removing nothing, when it holds one
    that can't be put back."""
    with _staging_held(staging_dir.parent):
        if os.path.lexists(staging_dir) and not _removed(staging_dir):
            raise PackageError(kept(staging_dir))
        work_root = staging_dir.parents[1]      # <workRoot>/staging/<version or extra>
        make_folder(work_root)                  # a new volume has none yet
        make_below(work_root, staging_dir)
        (staging_dir / SENTINEL).write_bytes(rec.json_bytes({
            "startedAt": utc_now(), "pid": os.getpid(), "host": socket.gethostname(),
            **(run or {}),
        }))


def _run(lib: ItemLibrary, handoff: str | None) -> dict[str, Any]:
    name = lib.build.version_name    # where the record holds names (half_added)
    return {"mode": lib.build.mode, "sourceId": lib.source.source_id, "handoff": handoff,
            "versionDir": lib.build.version_dir,
            **({"versionName": name} if name else {})}


def run_of(staging_dir: Path) -> dict[str, Any] | None:
    """What the run whose staging folder this is worked from ({mode,
    sourceId, handoff}, as its sentinel keeps it); None when it is gone,
    can't be read or doesn't say (an older packager's, or a run that could
    not read its handoff: UNREADABLE is no handoff to compare with)."""
    try:
        doc = json.loads((staging_dir / SENTINEL).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("handoff", UNREADABLE) == UNREADABLE:
        return None
    return doc


def note_missing(
    staging_dir: Path, missing: tuple[str, ...] | None,
    lacks: dict[str, list[str]] | None = None,
) -> None:
    """Keep in the run's sentinel which listed renditions the package it
    built lacks (packager.Built.missing), for whoever deletes the handoff,
    this run or a later one (missing_of), and what else it lacks that the
    title has (packager.Built.lacks; lacks_of), for whoever writes the step.
    None: nothing says, for a package in place that this run did not build.
    Before the package goes into the record; in one rename, so a run that
    dies leaves a sentinel that says the old thing or the new."""
    sentinel = staging_dir / SENTINEL
    doc = json.loads(sentinel.read_bytes())
    doc.pop("missing", None)
    doc.pop("lacks", None)
    doc.pop("subsMissing", None)          # where an earlier packager kept those names
    if missing is not None:
        doc["missing"] = list(missing)
    if lacks:
        doc["lacks"] = lacks
    draft = staging_dir / f"{SENTINEL}.tmp"
    draft.write_bytes(rec.json_bytes(doc))
    os.replace(draft, sentinel)


def missing_of(staging_dir: Path) -> list[str] | None:
    """The listed renditions the package built in this staging folder
    lacks; None when its sentinel does not say (an older packager's, one
    that is gone or can't be read, a package the run did not build)."""
    missing = (run_of(staging_dir) or {}).get("missing")
    if not isinstance(missing, list) or not all(isinstance(m, str) for m in missing):
        return None
    return missing


def lacks_of(staging_dir: Path) -> dict[str, list[str]]:
    """What the package built in this staging folder lacks that the title
    has, by the step details' names; nothing where its sentinel names
    nothing, is gone or can't be read. A sentinel an earlier packager wrote
    names only the subtitle files it did not find (`subsMissing`)."""
    try:
        doc = json.loads((staging_dir / SENTINEL).read_bytes())
        lacks = doc.get("lacks") or {"subs_missing": doc.get("subsMissing")}
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(lacks, dict):
        return {}
    return lacking({name: [n for n in names if isinstance(n, str)]
                    for name, names in lacks.items() if isinstance(names, list)})


def recorded_run(lib: ItemLibrary, handoff: str | None) -> Path | None:
    """The staging folder of a package run of this handoff whose version the
    catalog has recorded already, but not the step: the run died between the
    two (finish removes the folder after both). The version is the item's
    current one, and the record names the next one to build by now."""
    version_id = (lib.current or {}).get("versionId")
    if not isinstance(version_id, str) or not _UUID.fullmatch(version_id):
        return None
    staging = Path(lib.build.staging_dir).parent / version_id
    run = run_of(staging)
    if run is None or run.get("mode") == TAKEIN:
        return None
    same = (run["handoff"], run.get("sourceId")) == (handoff, lib.source.source_id)
    return staging if same else None


def recorded_takein(lib: ItemLibrary) -> bool:
    """Whether the version the record names holds the original of a takein
    the catalog has recorded already, but not its step (as recorded_run):
    the record names it to add the package to."""
    run = run_of(Path(lib.build.staging_dir)) if lib.build.mode == ADD else None
    return run is not None and run.get("mode") == TAKEIN


def of_older_handoff(lib: ItemLibrary, inbox: Path | None, handoff: str | None) -> bool:
    """Whether the version in place already was built from another handoff
    than this one: its run died, or its handover was not taken, and the item
    was encoded again since. By what that run worked from, or where nothing
    says, by a handoff written after the version was complete."""
    run = run_of(Path(lib.build.staging_dir))
    if run is not None:
        return _others(run["handoff"], handoff)
    if inbox is None or handoff is None:
        return False
    try:
        complete = (Path(lib.build.version_dir) / COMPLETE).stat().st_mtime_ns
        return _handoff_file(inbox).stat().st_mtime_ns > complete
    except OSError:
        return False


def packaged_handoff(staging_dir: str, handoff: str | None) -> str | None:
    """`handoff` where the run that built the version (or extra) in place,
    in this staging folder, says it is the one it packaged; else UNREADABLE, which is never deleted
    (drop_handoff). The times (of_older_handoff) don't say that: one no
    newer than the version may still have been written while it was built."""
    run = run_of(Path(staging_dir))
    return handoff if run is not None and run["handoff"] == handoff else UNREADABLE


def remove_staging(staging_dir: Path) -> None:
    """Best effort: the startup sweep takes what this leaves. An original
    a run renamed into it goes back first; a folder that still holds one
    stays (_removed)."""
    try:
        if not os.path.lexists(staging_dir) or _removed(staging_dir):
            return
    except OSError as e:
        log.warning("packager.remove_failed", path=str(staging_dir), error=str(e)[:200])
    log.warning("packager.staging.cleanup_failed", dir=str(staging_dir))


@contextmanager
def _staging_held(root: Path) -> Iterator[bool]:
    """The staging folders under `root` to one at a time: to a run while it
    puts back what an earlier one left and makes its own folder, and to the
    sweep, folder by folder, which leaves a run's own as too young. By a lock
    on `root` itself, so there is no file more; a share keeps one on a folder
    within this machine, where the two are. False where another keeps it."""
    if not root.is_dir():                   # a new volume: nothing to hold
        yield True
        return
    with _flocked(root, os.O_RDONLY) as held:
        yield held


def _removed(staging_dir: Path, cutoff: float | None = None) -> bool:
    """Remove a staging folder, one's own or held (_staging_held), once
    nothing of worth is in it (_emptied). False where an original stays in it, or where a run
    has begun in it since `cutoff`: one of another machine, which holds
    nothing here."""
    for _ in range(_LOOKS):
        if not _emptied(staging_dir) or (cutoff is not None and _begun_since(staging_dir, cutoff)):
            return False
        if _cleared(staging_dir):
            return True
    return False


def _begun_since(staging_dir: Path, cutoff: float) -> bool:
    try:
        return (staging_dir / SENTINEL).stat().st_mtime >= cutoff
    except FileNotFoundError:               # the folder's own time is of its clean-up
        return False


def _cleared(staging_dir: Path) -> bool:
    """Remove a staging folder _emptied has been through, and what comes into
    it meanwhile. False where a version folder or the note of an original is
    in it again: neither is ever removed by a listing."""
    for left in reversed(range(_LOOKS)):
        try:
            names = set(os.listdir(staging_dir))
        except FileNotFoundError:
            return True
        if names & {ORIGINAL_NOTE, *(folder.name for folder in _version_folders(staging_dir))}:
            return False
        storage.ensure()
        for path in (staging_dir / name for name in sorted(names)):
            if path.is_dir() and not path.is_symlink():
                _rmtree(path)
            else:
                path.unlink(missing_ok=True)
        try:
            os.rmdir(staging_dir)
        except FileNotFoundError:
            pass
        except OSError as e:
            if not left or e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            continue
        return True
    return False


def _emptied(staging_dir: Path) -> bool:
    """Whether the rest of a staging folder may now be removed: any original
    in it is back where it came from (releasable), and the version folder it
    was built in is gone, by the names a run writes there and never by what a
    listing finds (_remove_version). A step of a run that was killed may land
    in between (a storage of several, storage.py): what it brings stops the
    removal of that folder, and is looked at again. False, logged, where
    something stays."""
    for _ in range(_LOOKS):
        if not releasable(staging_dir):
            return False
        if storage.current is not None:
            for name in ("version", "source", "extra"):
                _aside(staging_dir / name)
        if all([_remove_version(folder) for folder in _version_folders(staging_dir)]):
            return True
    log.error("packager.staging.holds_files", dir=str(staging_dir),
              files=[str(p) for p in _strays(staging_dir)])
    return False


# What a folder of a run that has ended is called while it is removed.
_ENDED = ".ended"
# How often a folder is looked at that something may still be moved into.
_LOOKS = 3


def _aside(folder: Path) -> None:
    """Give a folder a killed run built another name before it is touched: a
    rename of it into the record that the run had sent, and that the storage
    carries out late, then finds nothing, instead of a folder half removed or
    one without its original."""
    with suppress(FileNotFoundError):
        os.rename(folder, folder.with_name(folder.name + _ENDED))


def _version_folders(staging_dir: Path) -> tuple[Path, Path]:
    return staging_dir / "version", staging_dir / f"version{_ENDED}"


def _remove_version(folder: Path) -> bool:
    """Remove a staged version folder by the names a run writes in it, and
    those a NAS or a desktop gives its own (rec.OS_ARTEFACTS). False where it
    then still holds something: an original, renamed into it only now."""
    if folder.is_symlink() or not folder.is_dir():
        return True
    storage.ensure()
    for name in (*reversed(CHAIN), VERSION_RECORD):
        (folder / name).unlink(missing_ok=True)
    for name in rec.PACKAGE_DIRS:
        if os.path.lexists(folder / name):
            _rmtree(folder / name)
    with suppress(FileNotFoundError):
        for name in filter(rec.OS_ARTEFACTS.match, os.listdir(folder)):
            _remove(folder / name)
    try:
        os.rmdir(folder)
    except FileNotFoundError:
        pass
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
        return False
    return True


def sweep_staging(work_root: Path, stale_after_seconds: float = STALE_STAGING_SECONDS) -> int:
    """Remove what runs that ended uncleanly left in <work_root>/staging/:
    each entry whose run started more than stale_after_seconds ago, by its
    sentinel (the entry itself when the run died before it wrote one), once
    the original such a run renamed into it is back where it came from;
    one that still holds an original stays (releasable), and so does one
    that holds the rest of a package half added (half_added). A younger one
    may be another replica's, at work. Each is looked at and removed while no
    run of this machine takes up a folder (_staging_held). Walks that folder
    only; of the library it lists only the version folder such an add names.
    Returns how many entries went."""
    t0 = time.monotonic()
    cutoff = time.time() - stale_after_seconds
    entries = _subdirs(work_root / "staging")
    removed = 0
    for entry in entries:
        if not _started_before(entry, cutoff):
            continue
        with _staging_held(entry.parent) as held:
            if held and _swept(entry, cutoff):
                log.info("packager.sweep.dead_staging", dir=str(entry))
                removed += 1
    log.info("packager.sweep.staging_done", entries=len(entries), removed=removed,
             elapsed_s=round(time.monotonic() - t0, 1))
    return removed


def _swept(entry: Path, cutoff: float) -> bool:
    """Remove one entry (sweep_staging), whose run is asked for again: it may
    be another by now."""
    if not (_started_before(entry, cutoff) and releasable(entry)):
        return False
    # Two looks must both find nothing to keep before anything goes: one may
    # be of a share that was away for it.
    if half_added(entry) or half_added(entry):
        log.warning("packager.sweep.half_added", dir=str(entry))
        return False
    try:
        return _removed(entry, cutoff)
    except OSError as e:
        log.warning("packager.remove_failed", path=str(entry), error=str(e)[:200])
        return False


def half_added(staging_dir: Path) -> bool:
    """Whether a staging folder may hold the rest of a package that an add's
    renames have begun to move into its version folder, which only the next
    run of that version completes (_complete_add): it still holds .complete,
    renamed last, and the version folder its sentinel names holds part of a
    package, or can't be listed. A sentinel that names none (an older
    packager's) says it by hls/, renamed first, being gone; one whose
    versionDir is no path says nothing, and its folder is kept. On a storage
    of several it is enough that the version folder is there and the package
    on the disk (_begun): the first of the renames may still land."""
    staged = staging_dir / "version"
    try:
        os.stat(staged / COMPLETE)
    except (FileNotFoundError, NotADirectoryError):
        return False              # nothing built whole, or all of it moved
    except OSError:
        return True
    try:
        run = json.loads((staging_dir / SENTINEL).read_bytes())
        vdir = run["versionDir"]
        # A run of a record that held names: by this service's own place for
        # the volume, which may be another than the run's.
        if isinstance(name := run.get("versionName"), str):
            vdir = mounts.table().path(name)
    except NameFault:
        return True               # a volume this service lacks: nothing is known
    except (OSError, ValueError, TypeError, KeyError):
        return not os.path.lexists(staged / "hls")
    if not isinstance(vdir, str) or not vdir:
        return True
    try:
        return bool(_package_parts(Path(vdir))) or (
            storage.current is not None and run.get(_FLUSHED) is True)
    except FileNotFoundError:
        return False              # no version folder: nothing to complete
    except OSError:
        return True


def releasable(staging_dir: Path) -> bool:
    """Whether a staging folder may be removed: the original a run renamed
    into it is put back where it came from first (restore_original); one
    still there — it can't be put back, or it is there without the run's
    note, a file of version/ that is no record — keeps the folder as it
    is, for an operator. Logged."""
    if not _original_back(staging_dir):
        return False
    try:
        strays = [str(p) for p in _strays(staging_dir)]
    except OSError as e:
        strays = [f"(version/ can't be listed: {str(e)[:200]})"]
    if strays:
        log.error("packager.staging.holds_files", dir=str(staging_dir), files=strays)
        return False
    return True


def _strays(staging_dir: Path) -> list[Path]:
    """What a staged version folder holds that no run built, nor the NAS
    (rec.OS_ARTEFACTS): an original."""
    found: list[Path] = []
    for folder in _version_folders(staging_dir):
        with suppress(FileNotFoundError, NotADirectoryError), os.scandir(folder) as it:
            found += sorted(
                Path(e.path) for e in it
                if e.name not in _RECORDS and not rec.OS_ARTEFACTS.match(e.name)
                and not (e.name in rec.PACKAGE_DIRS and e.is_dir(follow_symlinks=False)))
    return found


def kept(staging_dir: Path) -> str:
    """Why a run can't start, or go on, from a staging folder that holds an
    original, and where that is."""
    try:
        held = "".join(f" ({p})" for p in _strays(staging_dir)[:1])
    except OSError:
        held = ""
    return (f"{staging_dir} holds an original that can't be put back where it came from{held}: "
            f"the folder stays as it is, for an operator (the packager's log says more)")


def _moved(src: Path, dst: Path) -> bool:
    """Whether a rename that failed was carried out all the same: a share's
    client asks again where its server went away before it answered, and the
    second answer is "no such file". The caller saw nothing at `dst` before."""
    return os.path.lexists(dst) and not os.path.lexists(src)


def _rename(src: Path, dst: Path) -> None:
    """os.rename, of which "no such file" is no failure where it was carried
    out (_moved)."""
    try:
        os.rename(src, dst)
    except FileNotFoundError:
        if not _moved(src, dst):
            raise


def _write_down(path: Path, doc: dict[str, Any]) -> None:
    """A staging folder's note or sentinel in one rename, on the disk. Its
    draft has a name of its own: a killed run's rename of one, landing late,
    never moves this one half written."""
    draft = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(draft, "wb") as f:
        f.write(rec.json_bytes(doc))
        f.flush()
        os.fsync(f.fileno())
    os.replace(draft, path)
    storage.flush_names(path.parent)


def _noted(came_from: Path, to: Path, named: bool) -> dict[str, str]:
    """The original's note: the two places as this run has them and, where the
    record held names, their names too, as the sentinel keeps versionName: a
    later run may have the volume at another place."""
    doc = {"from": str(came_from), "to": str(to)}
    if named:
        table = mounts.table()
        doc |= {"fromName": table.name(str(came_from)), "toName": table.name(str(to))}
    return doc


def move_original_in(original: Path, staged: Path, staging_dir: Path, *,
                     named: bool = False) -> None:
    """Rename the original into the staged version folder, as `staged`:
    the last step before that folder is renamed into the record. The note
    of where it came from (ORIGINAL_NOTE) is written first, on disk before
    the rename, so a run that fails or dies from here on gives it back
    (restore_original). The file itself, never a link to it, never a
    copy, never over another file. named: the record held names."""
    if original.is_symlink():
        raise PackageError(f"the original {original} is a link: a version folder keeps the "
                           f"file itself")
    if os.path.lexists(staged):
        raise PackageError(f"{staged} is there already")
    note = staging_dir / ORIGINAL_NOTE
    _write_down(note, _noted(original, staged, named))
    try:
        _rename(original, staged)
    except OSError as e:
        if not os.path.lexists(staged):
            note.unlink(missing_ok=True)      # nothing moved
        if e.errno == errno.EXDEV:
            raise PackageError(
                f"the original {original} is not on the library's file system, so it can't be "
                f"renamed into its version folder: the arrivals must be on the library's "
                f"share") from e
        raise
    log.info("packager.library.original_staged", original=str(original), staged=str(staged))


def restore_original(staging_dir: Path) -> bool:
    """Put back where it came from an original a run renamed into its
    staged version folder and never into the record (the run failed, or
    died), by the note it left (ORIGINAL_NOTE): never over another file.
    True when no original of a run is left in the staging folder — none
    was moved in, it is back, or it went into the record with its version
    — and the note is gone; False, logged, when one is there that can't
    be put back. A folder it came from that is gone is made again, only
    beside the staged original (machine.make_beside).

    On a storage of several a rename the run had sent may still land, of the
    original into the staged folder or of that folder into the record. So
    the folder gets another name first (_aside): it is then in the record,
    its original in it, or never will be. And the note goes only once that
    folder is gone, which nothing can be renamed into any more.

    The note names the folder's other name before the folder has it. A
    packager that knows no such folder (an older one, after a rollback) takes
    such a note for one it can't read, and touches nothing. This one looks
    in both, with one storage too: it may have been one of several."""
    if not os.path.lexists(staging_dir / ORIGINAL_NOTE):
        return True
    with _staging_held(staging_dir.parent):
        return _original_back(staging_dir)


def _original_back(staging_dir: Path) -> bool:
    """restore_original, the staging folders held (_staging_held)."""
    note = staging_dir / ORIGINAL_NOTE
    if not os.path.lexists(note):
        return True
    try:
        doc = json.loads(note.read_bytes())
        came_from, staged = Path(doc["from"]), Path(doc["to"])
        # A note with names, by this service's own places for the volumes.
        named = "fromName" in doc
        if named:
            table = mounts.table()
            came_from, staged = (Path(table.path(doc[k])) for k in ("fromName", "toName"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, NameFault) as e:
        log.error("packager.library.original_note_unreadable", note=str(note), error=str(e)[:200])
        return False
    folders = _version_folders(staging_dir)
    if not came_from.is_absolute() or staged.parent not in folders:
        log.error("packager.library.original_note_unreadable", note=str(note),
                  error=f"from {came_from}, to {staged}")
        return False
    if storage.current is None:
        back = all([_put_back(folder / staged.name, came_from) for folder in folders])
    else:
        back = _taken_back(staging_dir, staged, came_from, named)
    if not back:
        return False
    try:
        note.unlink(missing_ok=True)
    except OSError as e:
        log.warning("packager.library.original_note_left", note=str(note), error=str(e)[:200])
    return True


def _put_back(staged: Path, came_from: Path) -> bool:
    """An original at `staged`, if one is there, back to `came_from`, never
    over another file. False, logged, where it can't be."""
    if not os.path.lexists(staged):
        return True
    why = None
    if os.path.lexists(came_from):
        if os.path.lexists(staged):          # else it went back between the two looks
            why = "a file is there"
    else:
        try:
            make_beside(staged, came_from.parent)
            os.rename(staged, came_from)
            storage.flush_names(came_from.parent)
        except OSError as e:
            if not _moved(staged, came_from):
                why = str(e)[:200]
    if why is not None:
        log.error("packager.library.original_not_restored", original=str(staged),
                  to=str(came_from), error=why)
        return False
    log.warning("packager.library.original_restored", original=str(came_from))
    return True


def _taken_back(staging_dir: Path, staged: Path, came_from: Path, named: bool) -> bool:
    """_put_back on a storage of several, until the staged folder is gone
    (restore_original). `staged`: where the note says the original is."""
    version, ended = _version_folders(staging_dir)
    aside = ended / staged.name
    try:
        if staged != aside and os.path.lexists(version):    # else it went into the record
            _write_down(staging_dir / ORIGINAL_NOTE, _noted(came_from, aside, named))
        for _ in range(_LOOKS):
            _aside(version)
            if not _put_back(aside, came_from):
                return False
            if _remove_version(ended):
                return True
        why = "its folder is not empty"
    except OSError as e:
        why = str(e)[:200]
    log.error("packager.library.original_not_restored", original=str(aside),
              to=str(came_from), error=why)
    return False


# ---------------------------------------------------------------- the chain

def close_chain(
    folder: Path, record: str, record_bytes: bytes, dirs: tuple[str, ...],
    package: Callable[[list[tuple[str, str, int]]], dict[str, Any]],
) -> bytes:
    """Close the chain over a folder holding `record` (version.json,
    extra.json, written already as record_bytes) and its package under
    `dirs`, in the record logic's order: checksums.sha256 over the record
    and every package file; package.json, the document package(listed)
    makes of what the checksums list; .complete with package.json's hash,
    last. Returns package.json's bytes."""
    listed = [rec.record_entry(record, record_bytes), *rec.package_files(str(folder), dirs)]
    sums, _ = rec.checksums(listed)
    (folder / SUMS).write_bytes(sums)
    body = rec.json_bytes(package(listed))
    (folder / PACKAGE_RECORD).write_bytes(body)
    (folder / COMPLETE).write_bytes(rec.complete(body))
    return body


def verify_chain(folder: Path, record: str, dirs: tuple[str, ...] = rec.PACKAGE_DIRS) -> str | None:
    """None when the folder's chain holds (libv2_records.chain_problems: the
    catalog's chain level, the package files' own digests unread), else
    what is wrong with it."""
    problems = rec.chain_problems(str(folder), record, dirs)
    return "; ".join(problems) if problems else None


# ---------------------------------------------------------------- placing

def place(staged: Path, target: Path) -> bool:
    """Rename a staged folder into the record, in one step, never over
    anything: False when the target is there already, whole or not (the
    caller says which it may be). Its parent is made as needed, beside the
    staged folder (machine.make_beside): with that gone, or the share,
    nothing is made. On a storage of several, the caller has what is renamed
    on the disk first (storage.flush), and the rename is, once this
    returns."""
    if os.path.lexists(target):
        return False
    make_beside(staged, target.parent)
    try:
        _rename(staged, target)
    except OSError as e:
        if e.errno == errno.EXDEV:
            raise PackageError(
                f"{staged} is not on the library's file system, so it can't be renamed into "
                f"{target}: the work root must be on the library's share") from e
        raise
    storage.flush_names(target.parent, staged.parent)
    log.info("packager.library.placed", dir=str(target))
    return True


# ---------------------------------------------------------------- versions

@dataclass(frozen=True)
class Placed:
    """A version or an extra whole in the record: its folder, its
    package.json as written, and the handover's sidecars (a version's):
    [{subtitleAssetId, rendition, path}], each subtitle file the catalog
    named mapped to the rendition made from it. reported_again: the folder
    was in place already, from a run whose handover was lost. original:
    where the original is in the version folder, when the run renamed it
    there. A version taken in has no package: no body, no package. stereo:
    what the stereo loudness did, where this run made the package (in no
    record: the done step's details)."""
    folder: Path
    body: bytes | None
    package: dict[str, Any] | None
    sidecars: list[dict[str, Any]]
    reported_again: bool = False
    original: Path | None = None
    stereo: StereoLoudness | None = None

    @property
    def complete(self) -> str | None:
        """What .complete holds: sha256:<hex of package.json>; None for a
        version taken in."""
        return rec.sha_bytes(self.body) if self.body is not None else None


@dataclass(frozen=True)
class SidecarCopy:
    """The copy a source folder keeps of a subtitle file that came with
    the original: its name there (the record logic's, subtitle-<n>…), the
    file it was copied from (a recorded copy: itself), and its bytes'
    sha256:<hex>, by which a file is known for it whatever it is called."""
    name: str
    path: Path
    sha256: str


def package_version(
    item: ClaimedItem, inputs: PackageInputs, *, options: PackageOptions,
    language_whitelist: list[str] | None = None, keep_original_if_single: bool = True,
    handoff: str | None = None, gone: Callable[[], bool] = lambda: False,
) -> Placed:
    """Package an item whose worker record carries a library block into
    its version folder (contract section 1.4, steps 1-9; the handover,
    step 10, is the worker's):

      1. the staging folder, empty but for its sentinel;
      2. the package, in <stagingDir>/version/;
      3. the source record in <stagingDir>/source/, unless the source is
         recorded already: ffprobe.json, the copies of the files beside
         the original, source.json, checksums.sha256;
      4. version.json; 5-7. the chain (checksums.sha256, package.json,
         .complete), then the package and the chain checked;
      8. the source renamed into <itemDir>/sources/<sourceId>/ (kept as it
         is when it is there with its checksums; an unfinished one there
         fails the run);
      9. for an `establish`, the original renamed into <stagingDir>/version/
         under the name the worker record gives it (move_original_in);
     10. the version renamed into <itemDir>/versions/<versionId>/.

    A version folder already there and whole is the work of a run whose
    handover was lost: it is reported again as it is, with the original
    an establish renamed into it; one that isn't whole fails the run.
    Neither is ever written over. A run that fails removes its staging
    folder, the original back where it came from first; one that dies
    leaves both to the next run of its version, or to the startup sweep,
    which put the original back the same way. `handoff` is the inputs'
    handoff_id, which the staging folder keeps (run_of). An add puts the package
    into the version folder there already (_add_package); a takein is
    never packaged (take_in). `gone`, asked right before the run puts the
    first thing into the record (for an add, the package), is whether the
    title was removed meanwhile: then nothing is put there and the staging
    folder goes (TitleGone). The record's subtitle
    files are looked at once, before anything is made (packager._looked_at),
    and a source record in place without the copy of one is completed."""
    lib = _library(item)
    if lib.build.mode == TAKEIN:
        raise PackageError("the worker record's build mode is takein: a takein is taken in, "
                           "never packaged")
    vdir = Path(lib.build.version_dir)
    sdir = Path(lib.source.record_dir)
    staging = Path(lib.build.staging_dir)
    if not restore_original(staging):
        raise PackageError(kept(staging))
    outside: list[str] = []

    def look() -> list[_SubtitleFile]:
        return [_looked_at(f) for f in _subtitles_of(item, lib, outside)]

    if lib.build.mode == ADD:
        return _add_package(item, lib, inputs, look, options=options,
                            language_whitelist=language_whitelist,
                            keep_original_if_single=keep_original_if_single, handoff=handoff,
                            gone=gone, outside=outside)
    if os.path.lexists(vdir):
        return _version_there(item, _for_a_finished_version(item, lib))
    files = look()
    if os.path.lexists(sdir) and not _summed(sdir):
        raise PackageError(_unfinished(lib))
    original = Path(item.path)
    if lib.build.mode == ESTABLISH:
        _at_its_arrival(original, lib)
        _named_as_its_source_names_it(item, lib)
    fixity = _check_original(original, lib.source.size_bytes, lib.source.qh1, "the original")
    open_staging(staging, _run(lib, handoff))
    try:
        return _stage_version(item, lib, inputs, files, staging, fixity, options=options,
                              language_whitelist=language_whitelist,
                              keep_original_if_single=keep_original_if_single, gone=gone,
                              outside=outside)
    except Exception as e:
        note_room(e)
        remove_staging(staging)
        raise


def _library(item: ClaimedItem) -> ItemLibrary:
    if item.library is None:
        raise PackageError("the worker record has no library block")
    return item.library


def _unfinished(lib: ItemLibrary) -> str:
    return (f"sources/{lib.source.source_id} exists unfinished (no {SUMS}): a source folder "
            f"is written once, and one another writer left half-written is never completed")


def _at_its_arrival(original: Path, lib: ItemLibrary) -> None:
    """An original a run renames into its version folder is a file at its
    arrival — checked before anything is built: one in the title's record
    already is another version's, and a link is not the file."""
    if Path(os.path.normpath(original)).is_relative_to(lib.item_dir):
        raise PackageError(f"the original {original} is in the title's record already: a run "
                           f"takes an original into its version folder from its arrival")
    if original.is_symlink():
        raise PackageError(f"the original {original} is a link: a version folder keeps the "
                           f"file itself")


def _names_its_original(source: dict[str, Any], lib: ItemLibrary) -> None:
    """A source record names its original as the version will keep it: a
    version's originals are its sources' files."""
    name = (source.get("file") or {}).get("name")
    if name != lib.build.original_name:
        raise PackageError(
            f"sources/{lib.source.source_id} names its original {name!r}, and the version "
            f"would keep it as {lib.build.original_name!r}: a version names its originals as "
            f"its sources do")


def _named_as_its_source_names_it(item: ClaimedItem, lib: ItemLibrary) -> None:
    """The name the worker record gives the original in its version folder
    is the one its source record has — or will have: the record logic
    names a source's file from the name it arrived under
    (library_original_name) — checked before anything is built."""
    sdir = Path(lib.source.record_dir)
    if _summed(sdir):
        _names_its_original(_recorded_source(sdir, lib.source.source_id)[0], lib)
    elif rec.library_original_name(Path(item.path).name) != lib.build.original_name:
        raise PackageError(
            f"the worker record names the original {lib.build.original_name!r} in its version "
            f"folder, and its source record would name it "
            f"{rec.library_original_name(Path(item.path).name)!r}: a version names its originals "
            f"as its sources do")


def _check_original(path: Path, size: int | None, recorded: str | None, what: str) -> str:
    """The original's qh1, once it is the file the catalog recorded at its
    arrival: its size and qh1, where the record names them. A record
    describes the bytes it was made from."""
    actual = path.stat().st_size
    if size is not None and actual != size:
        raise PackageError(f"{what} {path.name} is {actual} bytes, the catalog recorded {size}: "
                           f"it changed since it arrived")
    fixity = rec.qh1(str(path))
    if recorded is not None and fixity != recorded:
        raise PackageError(f"{what} {path.name} does not match the qh1 the catalog recorded: "
                           f"it changed since it arrived")
    return fixity


def _stage_version(
    item: ClaimedItem, lib: ItemLibrary, inputs: PackageInputs, files: list[_SubtitleFile],
    staging: Path, fixity: str, *,
    options: PackageOptions, language_whitelist: list[str] | None,
    keep_original_if_single: bool, gone: Callable[[], bool], outside: list[str],
) -> Placed:
    sid, vid = lib.source.source_id, lib.build.version_id
    vstage = staging / "version"
    vstage.mkdir()
    built = build_package(
        item.id, item.path, item.type, vstage, inputs=inputs, options=options,
        language_whitelist=language_whitelist, keep_original_if_single=keep_original_if_single,
        title=item.title, year=item.year, series_title=item.series_title,
        season_number=item.season_number, episode_number=item.episode_number,
        tmdb_id=item.tmdb_id, track_languages=item.track_languages,
        subtitle_files=files, codecs=HEVC_ONLY, outside=outside,
    )
    probe = records.probe_original(Path(item.path))
    now = utc_now()
    vdir = Path(lib.build.version_dir)

    # The records name the source record's copies, so they are written with
    # it: again, where that record moves under this run.
    def record() -> Placed:
        of = _source_of(item, lib, files, staging, probe, fixity, now)
        source, copies = of.record, of.copies
        sidecars = {sub_id: f"sources/{sid}/{c.name}"
                    for sub_id, c in _copies_of(built.from_files, copies).items()}

        version = rec.json_bytes(records.version_record(lib, source, probe, now))
        (vstage / VERSION_RECORD).write_bytes(version)
        peak = rec.peak_bandwidth(str(vstage), built.manifest["hls"]["master"])
        package_id = str(uuid.uuid4())
        body = close_chain(vstage, VERSION_RECORD, version, rec.PACKAGE_DIRS, lambda listed:
                           records.package_record(
                               package_id, built, listed, source, probe, sidecars, peak, now,
                               beside_original=lib.build.original_name is not None))
        package = json.loads(body)
        _verify_staged(vstage, package)
        problem = verify_chain(vstage, VERSION_RECORD)
        if problem is not None:
            raise PackageError(f"the staged version is not whole: {problem}", reasons.NOT_WHOLE)

        note_missing(staging, built.missing, built.lacks)
        if not _into_the_record(item, lib, staging, of, gone):
            note_missing(staging, None)           # another run's version
            return _version_there(item, files)
        log.info("packager.library.version", item_id=item.id, version_id=vid,
                 package_id=package_id, source_recorded_now=of.new,
                 files=package["checksums"]["files"], bytes=package["checksums"]["bytes"],
                 original=lib.build.original_name)
        return Placed(vdir, body, package, _handover(files, package, copies, sid),
                      original=vdir / lib.build.original_name if lib.build.original_name else None,
                      stereo=built.stereo)

    return _again_while_moved(item, staging, record)


@dataclass(frozen=True)
class _Source:
    """The source record a run's version names, and its copies. `new`: it is
    staged in <stagingDir>/source/, to be renamed into the record. Else it
    is the one in place, and where `completes` it lacks something that is
    staged there: the copies of `added`, the record that lists them, and
    the checksums over all of it — made of the record in place as `read`,
    its source.json and checksums.sha256."""
    record: dict[str, Any]
    copies: list[SidecarCopy]
    new: bool
    added: tuple[str, ...] = ()
    completes: bool = False
    read: tuple[bytes, bytes] | None = None


class _Moved(PackageError):
    """The source record in place is not as this run read it: another run
    writes it, and the completion starts again."""


# How often a run reads a source record that keeps changing under it.
_COMPLETIONS = 4


def _source_of(
    item: ClaimedItem, lib: ItemLibrary, files: list[_SubtitleFile], staging: Path,
    probe: records.OriginalProbe, fixity: str, now: str,
) -> _Source:
    """The version's source record and its copies: staged in
    <stagingDir>/source/ unless the source is recorded already, else read,
    and what it lacks staged there (_completion) — and, for a run that
    renames the original into the version folder, one that names its
    original as the version keeps it, whichever it is."""
    sdir = Path(lib.source.record_dir)
    if not _summed(sdir):
        source = _Source(*_stage_source(staging / "source", item, lib, probe, fixity, now,
                                        files=files), new=True)
    else:
        source = _completion(staging / "source", lib, files)
    if lib.build.original_name is not None:
        _names_its_original(source.record, lib)
    return source


def _source_into_the_record(
    item: ClaimedItem, lib: ItemLibrary, staging: Path, source: _Source,
) -> None:
    """A source record staged now is renamed into sources/<sourceId>/ (an
    unfinished one there fails the run). The one in place gets what it lacks:
    the copies, never over a file (_place_new), then source.json, then the
    checksums. A run that dies in between leaves what the next one finishes
    (_completion).

    Another run may write the same record: one at a time where the storage
    locks (_locked), and since it may not, the record is read again once
    written, and also by a run with nothing to add. _Moved, and the caller
    starts again, where there is a record in the staged one's place, where
    the one in place is no longer as this run read it, where a copy's name
    has other bytes by now, or where the record is not this run's, or not
    whole, once written; checksums that ended over another's source.json are
    written again first (_mend). A record that stays not whole fails the run,
    which names what of it. A copy this run put there and no list names is
    taken out again (_take_out), whatever error ends the run."""
    with _locked(Path(lib.source.record_dir), staging.parent):
        _write_the_source(item, lib, staging, source)


# The refusals of the lock this process has met, each logged once.
_lock_refused: list[int | None] = []
# How long a run waits for another's lock before it goes on without.
_LOCK_SECONDS = 120.0


def _waits(_locked: Path) -> None:
    time.sleep(1)


@contextmanager
def _locked(sdir: Path, staging_root: Path) -> Iterator[None]:
    """One writer of a source record at a time, by a lock on a file in the
    work tree every run of the title shares, <staging>/.source-<sourceId>.lock,
    which stays there; the kernel lets the lock go with its run. Not in the
    title's record: that holds only what the library's checker knows. A help
    and no more, since a share may ignore it: whatever refuses it, and a run
    that another keeps waiting for _LOCK_SECONDS, is gone on without."""
    with _flocked(staging_root / f".source-{sdir.name}.lock", os.O_RDWR | os.O_CREAT):
        yield


@contextmanager
def _flocked(path: Path, flags: int) -> Iterator[bool]:
    """A lock on `path`, waited for _LOCK_SECONDS; False where another still
    keeps it then. Where a lock is refused there is none, and that is no
    False."""
    held: int | None = None
    ours = True
    try:
        try:
            held = os.open(path, flags, 0o666)
            deadline = time.monotonic() + _LOCK_SECONDS
            while True:
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        log.warning("packager.library.lock_kept", path=str(path),
                                    seconds=_LOCK_SECONDS)
                        ours = False
                        break
                    _waits(path)
        except OSError as e:
            if e.errno not in _lock_refused:
                _lock_refused.append(e.errno)
                log.warning("packager.library.no_lock", path=str(path), why=e.strerror)
        yield ours
    finally:
        if held is not None:
            with suppress(OSError):
                os.close(held)


def _write_the_source(
    item: ClaimedItem, lib: ItemLibrary, staging: Path, source: _Source,
) -> None:
    """_source_into_the_record, under its lock."""
    sdir, staged = Path(lib.source.record_dir), staging / "source"
    sid = lib.source.source_id
    if staged.is_dir():
        storage.flush(staged)
    if source.new:
        if not place(staged, sdir):
            if not _summed(sdir):
                raise PackageError(_unfinished(lib))
            log.info("packager.library.source_there", item_id=item.id, source_id=sid)
            raise _Moved(f"sources/{sid} was recorded by another run")
        _must_be_whole(sdir)
        return
    if not source.completes:
        _must_be_whole(sdir)
        return

    def unmoved() -> None:
        if _as_it_is(sdir) != source.read:
            raise _Moved(f"sources/{sid} changed while it was completed")

    unmoved()
    digests = {c.name: c.sha256 for c in source.copies if c.name in source.added}
    put: list[str] = []
    try:
        for name in source.added:
            there = _digest_at(sdir / name)
            if there is None:
                if _place_new(staged / name, sdir / name):
                    put.append(name)
                    continue
                there = _digest_at(sdir / name)
            if there != digests[name]:            # else a run that died put it there
                raise _Moved(f"sources/{sid} got another {name} while it was completed")
        unmoved()                 # again: the copies take their time on a share
        mine = (staged / records.SOURCE_RECORD).read_bytes(), (staged / SUMS).read_bytes()
        os.replace(staged / records.SOURCE_RECORD, sdir / records.SOURCE_RECORD)
        os.replace(staged / SUMS, sdir / SUMS)
        storage.flush_names(sdir)
        if _as_it_is(sdir) != mine or _source_fault(sdir) is not None:
            _mend(sdir, staged, mine)
            raise _Moved(f"sources/{sid} changed while it was completed")
    except Exception:            # a run that is killed takes nothing out: the next one does
        # On a storage of several it stays for the next run, which takes it
        # over: a removal that landed late would take that one's.
        if storage.current is None:
            _take_out(sdir, {name: digests[name] for name in put})
        raise
    log.info("packager.library.source_completed", item_id=item.id,
             source_id=sid, added=list(source.added) or None)


# What a storage says that makes no hard link.
_NO_LINKS = frozenset({errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS,
                       errno.EMLINK, errno.EXDEV})


def _place_new(src: Path, dst: Path) -> bool:
    """`src` at `dst`, never over a file there: a hard link, which is made
    only where nothing is; where the storage has none, a file created as a
    new one only (O_EXCL), its bytes read back. On a storage of several that
    has no links it is renamed there, whole: what a killed run wrote half, or
    removes late, would cost the next one's. False where something is there."""
    try:
        os.link(src, dst)
    except FileExistsError:
        return False
    except OSError as e:
        if e.errno not in _NO_LINKS:
            raise
    else:
        return True
    if storage.current is not None:
        if os.path.lexists(dst):
            return False
        _rename(src, dst)
        return True
    data = src.read_bytes()
    try:
        out = open(dst, "xb")
    except FileExistsError:
        return False
    try:
        with out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if dst.read_bytes() != data:
            raise PackageError(f"{dst.name} of a source record holds not the bytes written to it")
    except BaseException:
        with suppress(OSError):
            dst.unlink()                        # this run made it
        raise
    return True


def _take_out(sdir: Path, copies: dict[str, str]) -> None:
    """Remove the copies a run put into a source record that no list names:
    each only where source.json, read again right before, does not name it
    and it is still this run's bytes. Where that can't be told it stays, and
    the log names it."""
    for name, digest in copies.items():
        try:
            doc = json.loads(_bytes_of(sdir / records.SOURCE_RECORD))
            if name in {str(e.get("file") or "").rsplit("/", 1)[-1]
                        for e in doc.get("sidecars") or []}:
                continue
            if _digest_at(sdir / name) == digest:
                storage.ensure()
                (sdir / name).unlink()
                continue
            why = "not this run's bytes"
        except (OSError, ValueError, AttributeError, NotReady, PackageError) as e:
            why = str(e)
        log.warning("packager.library.copy_left", path=str(sdir / name), why=why)


def _source_fault(sdir: Path) -> str | None:
    """What of a source record is not whole: checksums.sha256 lists
    source.json and every copy it names, and every file it lists is there
    with the bytes it says. None where the record is whole. A storage that
    can't say is waited for."""
    try:
        listed, bad = _listed(sdir)
        doc = json.loads(_bytes_of(sdir / records.SOURCE_RECORD))
    except FileNotFoundError as e:
        return f"{Path(e.filename).name} is not there"
    except ValueError:
        return f"{records.SOURCE_RECORD} is no record"
    except OSError as e:
        _blame("the source record can't be read", e.strerror or "",
               sdir / records.SOURCE_RECORD, sdir / SUMS)
        raise
    if bad:
        return f"{SUMS} has a line that names no file"
    named = {records.SOURCE_RECORD, *_named_copies(sdir, doc)}
    if unlisted := sorted(named - listed.keys()):
        return f"{SUMS} does not list {unlisted[0]}"
    for name, digest in sorted(listed.items()):
        there = _digest_at(sdir / name)
        if there is None:
            return f"{name} is not there"
        if there != f"sha256:{digest}":
            return f"{name} has other bytes than {SUMS} says"
    return None


def _named_copies(sdir: Path, doc: Any) -> dict[str, str]:
    """The files in its own folder a source.json names, each with the digest
    it gives it."""
    prefix = f"sources/{sdir.name}/"
    entries = doc.get("sidecars") if isinstance(doc, dict) else None
    return {e["file"].removeprefix(prefix): str(e.get("sha256") or "")
            for e in entries or []
            if isinstance(e, dict) and str(e.get("file") or "").startswith(prefix)}


def _must_be_whole(sdir: Path) -> None:
    if (fault := _source_fault(sdir)) is not None:
        raise _Moved(f"sources/{sdir.name} is not whole: {fault}", reasons.NOT_WHOLE)


def _mend(sdir: Path, staged: Path, mine: tuple[bytes, bytes]) -> None:
    """checksums.sha256 written again over the source.json in place, for a
    record that is not whole while one of those two is this run's: two runs
    wrote at once, and the checksums of one ended over the source.json of the
    other. Only where every copy that source.json names, and the probe, is
    there with the bytes it and the checksums say."""
    if _source_fault(sdir) is None:
        return
    body, sums = _as_it_is(sdir)
    if body != mine[0] and sums != mine[1]:
        return                                  # another's, both: it reads them itself
    try:
        probe = _listed(sdir)[0].get(records.PROBE_FILE)
    except OSError as e:
        _blame("the source record can't be read", e.strerror or "", sdir / SUMS)
        raise
    try:
        want = {records.PROBE_FILE: f"sha256:{probe}", **_named_copies(sdir, json.loads(body))}
    except ValueError:
        return
    if any(_digest_at(sdir / name) != digest for name, digest in want.items()):
        return
    again, _ = rec.checksums([
        rec.record_entry(records.SOURCE_RECORD, body),
        *((name, digest.removeprefix("sha256:"), 0) for name, digest in want.items()),
    ])
    (staged / SUMS).write_bytes(again)
    os.replace(staged / SUMS, sdir / SUMS)
    log.warning("packager.library.source_mended", path=str(sdir))


# Every look at a file of a source record is taken twice where it is refused
# (_looked_twice), as a subtitle file's is.
def _summed(sdir: Path) -> bool:
    """Whether a source record's checksums.sha256, written last, is there."""
    return _looked_twice((sdir / SUMS).is_file)


def _bytes_of(path: Path) -> bytes:
    return _looked_twice(path.read_bytes)


def _listed(sdir: Path) -> tuple[dict[str, str], list[str]]:
    """What a source record's checksums.sha256 lists, and its other lines."""
    return _looked_twice(lambda: rec.read_sums(str(sdir / SUMS)))


def _as_it_is(sdir: Path) -> tuple[bytes, bytes]:
    """A source record's source.json and checksums.sha256, their bytes."""
    try:
        return _bytes_of(sdir / records.SOURCE_RECORD), _bytes_of(sdir / SUMS)
    except OSError as e:
        _blame("the source record can't be read", e.strerror or "",
               sdir / records.SOURCE_RECORD, sdir / SUMS)
        raise


def _digest_at(path: Path) -> str | None:
    """The digest of the file at a path; None where nothing is there, and ""
    where what is there is no file. A look or a read that fails is neither: a
    storage that fails is waited for, and nothing is said of the file. One
    file that fails for 10 minutes while the record's source.json reads fails
    the title (_one_file)."""
    def look() -> str:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return ""
        return rec.sha_file(str(path))

    try:
        return _looked_twice(look)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        if e.errno not in _DENIED | _NO_WAIT_MENDS:
            one = _SubtitleFile(path, "", "", False,
                                original=path.with_name(records.SOURCE_RECORD))
            raise _one_file(one, e, "a file of a source record",
                            f"its {records.SOURCE_RECORD}") from e
        _blame(f"{path.name} of a source record can't be read", e.strerror or "", path)
        raise


def _again_while_moved(item: ClaimedItem, staging: Path, attempt: Callable[[], Placed]) -> Placed:
    """attempt(), which reads the source record and puts the run into the
    record; again, what it staged of the source gone, for as long as that
    record moves under it (_Moved), _COMPLETIONS times in all."""
    for n in range(1, _COMPLETIONS):
        try:
            return attempt()
        except _Moved as e:
            log.warning("packager.library.source_moved", item_id=item.id, attempt=n,
                        error=str(e))
            storage.ensure()
            shutil.rmtree(staging / "source", ignore_errors=True)
    return attempt()


def _into_the_record(
    item: ClaimedItem, lib: ItemLibrary, staging: Path, source: _Source,
    gone: Callable[[], bool],
) -> bool:
    """A staged version into the record: the source first
    (_source_into_the_record), then, for a run that takes the original into
    the version folder, the original renamed into the staged one, last, and
    that renamed into versions/<versionId>/. False when a version folder is
    there already: the original is back where it came from, and the caller
    says what is there. A title `gone` meanwhile gets nothing in the record
    (TitleGone). On a storage of several the staged version is on the disk
    before the original moves, which may take long: until then the original is
    where the catalog knows it."""
    if gone():
        raise TitleGone(item.id)
    _source_into_the_record(item, lib, staging, source)
    if os.path.lexists(lib.build.version_dir):    # another run's: it may hold the original
        return False
    vstage = staging / "version"
    storage.flush(vstage)
    if lib.build.original_name is not None:
        original = Path(item.path)
        move_original_in(original, vstage / lib.build.original_name, staging, named=item.named)
        storage.flush_names(vstage, original.parent)
    if place(vstage, Path(lib.build.version_dir)):
        return True
    if not restore_original(staging):
        raise PackageError(kept(staging))
    return False


def _add_package(
    item: ClaimedItem, lib: ItemLibrary, inputs: PackageInputs,
    look: Callable[[], list[_SubtitleFile]], *,
    options: PackageOptions, language_whitelist: list[str] | None, keep_original_if_single: bool,
    handoff: str | None, gone: Callable[[], bool], outside: list[str],
) -> Placed:
    """Add a package to a version folder that holds only its original
    (build mode add), its version.json as it is, never written again:

      1. the staging folder, empty but for its sentinel;
      2. the package, in <stagingDir>/version/, with a copy of the
         version's version.json beside it;
      3. the chain over the two (checksums.sha256, package.json,
         .complete), then the package and the chain checked;
      4. the package's folders (hls/, subs/, trickplay/) renamed into the
         version folder — its subtitles one by one into a subs/ there
         already, beside the subtitles the catalog attached to the version
         — then its chain — checksums.sha256, package.json, .complete last
         — once version.json is still the record the chain lists; then the
         chain checked there (_add_into).

    A version folder whose package is complete is the work of a run whose
    handover was lost, and is reported again as it is. One that holds part
    of a package and no .complete — an add that died between its renames
    — is completed from what that run left in staging when that is the
    rest of it (_complete_add); else the run fails, and the folder stays as
    it is. A subs/ that holds only the subtitles the catalog attached to
    the version is no part of a package (_package_parts). A run that fails
    before its renames removes its staging folder; one whose renames failed
    moves back what they moved, and one that can't keeps it, for the next
    run to complete. On a storage of several nothing is moved back: a rename
    back that landed late would take a part out of the finished package. And
    a package that is on the disk in staging, whose first rename may still
    land, is kept, completed and not built again (_begun)."""
    vid, sid = lib.build.version_id, lib.source.source_id
    vdir, sdir = Path(lib.build.version_dir), Path(lib.source.record_dir)
    staging = Path(lib.build.staging_dir)
    version = _holding_its_original(item, lib)
    parts = _package_parts(vdir)
    if COMPLETE in parts:
        return _version_there(item, _for_a_finished_version(item, lib))
    if parts or _begun(staging, version):
        return _complete_add(item, lib, _for_a_finished_version(item, lib), version, parts, gone)
    files = look()
    original = Path(item.path)
    _check_original(original, lib.source.size_bytes, lib.source.qh1, "the original")
    if not _summed(sdir):
        raise PackageError(f"versions/{vid} is there, but its source sources/{sid} is not")
    open_staging(staging, _run(lib, handoff))
    vstage = staging / "version"
    try:
        vstage.mkdir()
        built = build_package(
            item.id, item.path, item.type, vstage, inputs=inputs, options=options,
            language_whitelist=language_whitelist,
            keep_original_if_single=keep_original_if_single,
            title=item.title, year=item.year, series_title=item.series_title,
            season_number=item.season_number, episode_number=item.episode_number,
            tmdb_id=item.tmdb_id, track_languages=item.track_languages,
            subtitle_files=files, codecs=HEVC_ONLY, outside=outside,
        )
        probe = records.probe_original(original)
        now = utc_now()
        source, copies = _recorded_source(sdir, sid)
        sidecars = {sub_id: f"sources/{sid}/{c.name}"
                    for sub_id, c in _copies_of(built.from_files, copies).items()}
        (vstage / VERSION_RECORD).write_bytes(version)
        peak = rec.peak_bandwidth(str(vstage), built.manifest["hls"]["master"])
        package_id = str(uuid.uuid4())
        body = close_chain(vstage, VERSION_RECORD, version, rec.PACKAGE_DIRS, lambda listed:
                           records.package_record(package_id, built, listed, source, probe,
                                                  sidecars, peak, now, beside_original=True))
        package = json.loads(body)
        _verify_staged(vstage, package)
        problem = verify_chain(vstage, VERSION_RECORD)
        if problem is not None:
            raise PackageError(f"the staged package is not whole: {problem}", reasons.NOT_WHOLE)
        if gone():
            raise TitleGone(item.id)
        _done_over_a_whole_record(vid, sdir)
        note_missing(staging, built.missing, built.lacks)
        _add_into(vstage, vdir, version, _package_parts(vstage))
    except Exception as error:
        note_room(error)
        try:
            left = _package_parts(vdir)
            begun = _begun(staging, version)
        except OSError as e:          # not known to be empty: the rest stays
            left, begun = [f"(can't be listed: {str(e)[:200]})"], False
        if left or begun:
            log.error("packager.library.add_unfinished", item_id=item.id, version_id=vid,
                      parts=left, staging=str(staging))
        else:
            remove_staging(staging)
        raise
    log.info("packager.library.package_added", item_id=item.id, version_id=vid,
             package_id=package_id, files=package["checksums"]["files"],
             bytes=package["checksums"]["bytes"])
    return Placed(vdir, body, package, _handover(files, package, copies, sid), stereo=built.stereo)


def _begun(staging: Path, version: bytes) -> bool:
    """Whether an add on a storage of several that failed or was killed had
    built its package, for the version.json that is there, and may have sent
    the first of its renames: whatever lands late, the next run carries out
    the same ones. Only a package that is known to be on the disk: a flush
    that failed says so once, and the next succeeds without the bytes."""
    if storage.current is None:
        return False
    vstage = staging / "version"
    try:
        run = json.loads((staging / SENTINEL).read_bytes())
        return run.get("mode") == ADD and run.get(_FLUSHED) is True \
            and (vstage / VERSION_RECORD).read_bytes() == version \
            and set(CHAIN) <= set(os.listdir(vstage))
    except (FileNotFoundError, NotADirectoryError, ValueError, AttributeError):
        return False


# What an add's sentinel says once its package is on the disk.
_FLUSHED = "flushed"


def _note_flushed(staging: Path) -> None:
    """Say in an add's sentinel, before the first of its renames, that its
    package is on the disk (_begun). Nothing with one storage."""
    sentinel = staging / SENTINEL
    if storage.current is None:
        return
    try:
        doc = json.loads(sentinel.read_bytes())
    except (FileNotFoundError, ValueError):     # an older packager's add, begun already
        return
    if doc.get(_FLUSHED) is not True:
        _write_down(sentinel, {**doc, _FLUSHED: True})


def _holding_its_original(item: ClaimedItem, lib: ItemLibrary) -> bytes:
    """version.json, as it is, of the version folder an add adds a package
    to: this version's record, of this source, keeping the original the
    worker record names, which is there, in that folder — and nothing but
    those and what a package adds (a subs/ of the subtitles the catalog
    attached to the version among it). Raises PackageError for any other."""
    vid, sid = lib.build.version_id, lib.source.source_id
    vdir = Path(lib.build.version_dir)
    if not vdir.is_dir():
        raise PackageError(f"versions/{vid} is not there: a package is added to the version "
                           f"folder that holds its original")
    try:
        data = (vdir / VERSION_RECORD).read_bytes()
        version = json.loads(data)
        entries = sorted(os.listdir(vdir))
    except (OSError, ValueError) as e:
        raise PackageError(f"versions/{vid} can't be read: {e}") from e
    if not isinstance(version, dict) or version.get("versionId") != vid \
            or sid not in (version.get("sourceIds") or []):
        raise PackageError(f"versions/{vid} holds the record of another version or source")
    keeps = [n for n in version.get("originalFiles") or [] if isinstance(n, str)]
    original = Path(os.path.normpath(item.path))
    if original.parent != vdir or original.name not in keeps:
        raise PackageError(f"the original {item.path} is not one versions/{vid} keeps "
                           f"({', '.join(keeps) or 'none'}): a package is added to the version "
                           f"that holds its original")
    if original.is_symlink() or not original.is_file():
        raise PackageError(f"versions/{vid} keeps its original {original.name}, which is not "
                           f"there")
    others = [n for n in entries
              if n not in {VERSION_RECORD, *keeps, *rec.PACKAGE_DIRS, *CHAIN}]
    if others:
        raise PackageError(f"versions/{vid} holds what no version folder does "
                           f"({', '.join(others)}): a version folder is never written over")
    return data


def _package_parts(folder: Path) -> list[str]:
    """What of a package a folder holds: its folders, then its chain, in
    the order an add renames them. A subs/ that holds only the subtitles
    the catalog attached to the version, or nothing, is none of it
    (_attached_only). By one listing: raises OSError where the folder can't
    be listed, which is not to say that it holds nothing."""
    there = set(os.listdir(folder))
    return [n for n in (*rec.PACKAGE_DIRS, *CHAIN) if n in there
            and not (n == SUBS and _attached_only(folder / n))]


def _attached_only(subs: Path) -> bool:
    """Whether the folder subs (a version folder's subs/) holds only
    subtitles the catalog attached to the version — files directly in it,
    named by their bytes as the record logic's attached_subtitle reads one
    — or nothing: no file of a package."""
    if subs.is_symlink() or not subs.is_dir():
        return False
    try:
        entries = list(os.scandir(subs))
    except OSError:
        return False
    return all(e.is_file(follow_symlinks=False) and rec.attached_subtitle(f"{SUBS}/{e.name}")
               for e in entries)


def _beside(staged: Path, subs: Path) -> list[str]:
    """What of the staged folder's entries the folder subs holds by the
    same name already: none, when they can go in beside what it holds. One
    that has left the staged folder meanwhile has just been moved there."""
    return sorted(n for n in os.listdir(staged) if _both(staged / n, subs / n))


def _both(staged: Path, there: Path) -> bool:
    return os.path.lexists(there) and os.path.lexists(staged)


def _add_into(vstage: Path, vdir: Path, version: bytes, names: list[str]) -> None:
    """Rename `names` — a staged package's folders, then its chain, .complete
    last — from vstage into the version folder vdir, never over anything,
    once vdir's version.json is still `version`, the record the chain
    lists; then check the chain there. Into a subs/ the version folder has
    already (the subtitles the catalog attached to the version, or those of
    an add that died between them) the staged subtitles go one by one,
    beside what it holds and never over a file of the same name, and the
    staged subs/ goes once empty. A step that fails moves back what this
    moved, logging what it can't; on a storage of several it stays, and the
    next run completes it."""
    moved: list[tuple[Path, Path]] = []
    try:
        if (vdir / VERSION_RECORD).read_bytes() != version:
            raise PackageError(f"versions/{vdir.name}/version.json changed while its package "
                               f"was built")
        storage.flush(vstage)
        _note_flushed(vstage.parent)
        for name in names:
            src, dst = vstage / name, vdir / name
            if name == SUBS and _both(src, dst) and dst.is_dir() and not dst.is_symlink():
                there = _beside(src, dst)
                if there:
                    raise PackageError(f"versions/{vdir.name}/{SUBS}/{there[0]} is there already: "
                                       f"a version folder is never written over")
                for entry in sorted(os.listdir(src)):
                    _rename(src / entry, dst / entry)
                    moved.append((src / entry, dst / entry))
                src.rmdir()
                continue
            if _both(src, dst):
                raise PackageError(f"versions/{vdir.name}/{name} is there already: a version "
                                   f"folder is never written over")
            _rename(src, dst)
            moved.append((src, dst))
        storage.flush_names(vdir, *(vdir / n for n in (SUBS,) if (vdir / n).is_dir()))
        problem = verify_chain(vdir, VERSION_RECORD)
        if problem is not None:
            raise PackageError(f"versions/{vdir.name} with its package added is not whole: "
                               f"{problem}", reasons.NOT_WHOLE)
    except Exception:
        for src, dst in reversed(moved) if storage.current is None else ():
            try:
                src.parent.mkdir(exist_ok=True)  # the staged subs/, gone once emptied
                os.rename(dst, src)
            except OSError as e:
                log.error("packager.library.add_undo_failed", path=str(dst), error=str(e)[:200])
        raise


def _complete_add(
    item: ClaimedItem, lib: ItemLibrary, files: list[_SubtitleFile], version: bytes,
    parts: list[str], gone: Callable[[], bool],
) -> Placed:
    """Complete an add that died between its renames: the rest of its
    package renamed from its staging folder into the version folder, once
    it is all there — each part of it in one of the two, none in both but
    the subtitles, which an add puts into a subs/ there already one by one
    and which the two then hold none of by the same name, its chain among
    them, and the staged copy of version.json the version folder's own —
    and the chain then holds. Else the run fails, and nothing is moved. For
    a title `gone` meanwhile the rest is removed with its staging folder,
    and the version folder is left as it is (TitleGone)."""
    vid = lib.build.version_id
    vdir = Path(lib.build.version_dir)
    vstage = Path(lib.build.staging_dir) / "version"
    try:
        rest = _package_parts(vstage)
    except (FileNotFoundError, NotADirectoryError):
        if vstage.is_dir():       # a second look finds it: the first missed it
            raise
        rest = []
    # A rename a killed run had sent may land between the two lists: they are
    # of one moment once the first still holds after the second.
    while storage.current is not None and vstage.is_dir():
        parts = _package_parts(vdir)
        before, rest = rest, _package_parts(vstage)
        if rest == before:
            break
    try:
        same = (vstage / VERSION_RECORD).read_bytes() == version
    except OSError:
        same = False
    both = set(rest) & set(parts)
    if both - {SUBS} or (SUBS in both and _beside(vstage / SUBS, vdir / SUBS)) \
            or not all(n in rest or n in parts for n in CHAIN) or not same:
        raise PackageError(
            f"versions/{vid} holds part of a package ({', '.join(parts)}) and no {COMPLETE}, "
            f"and its staging folder doesn't hold the rest of it: a version folder is never "
            f"written over")
    log.warning("packager.library.add_completing", item_id=item.id, version_id=vid,
                there=parts, rest=rest)
    if gone():
        remove_staging(Path(lib.build.staging_dir))
        raise TitleGone(item.id)
    _add_into(vstage, vdir, version, rest)
    return _version_there(item, files)


def _sidecar_entry(sid: str, n: int, draft: Path, f: _SubtitleFile) -> dict[str, Any]:
    """The record logic's entry of the copy at `draft` of the subtitle file
    f, the nth of its source."""
    # The record keeps the catalog's language as BCP 47 ("ger" -> "de"):
    # the worker record hands the packager its ISO 639-2 code.
    return rec.sidecar_entry(sid, n, str(draft), f.path.name,
                             language=rec.lang(f.language)[0] if f.language != "und" else None,
                             forced=f.forced)


def _stage_source(
    folder: Path, item: ClaimedItem, lib: ItemLibrary, probe: records.OriginalProbe,
    fixity: str, now: str, *, files: list[_SubtitleFile] | None = None,
) -> tuple[dict[str, Any], list[SidecarCopy]]:
    """sources/<sid>/ in staging (contract sections 3.2, 3.3), in the
    record logic's order: a copy of each subtitle file the catalog named
    that is there, numbered from 1 in the catalog's order, under the name
    the record logic gives it (subtitle-<n>.<lang>[.forced][.sdh].<ext>:
    libv2_records.sidecar_entry) — and of nothing else that sat beside the
    original; source.json and its ffprobe.json; the checksums over all of
    them, last. `files` are the run's look at them (packager._looked_at):
    each copy is the bytes the package was made from, written under a draft
    name and described from them before it gets its name. Returns the record
    and the copies."""
    folder.mkdir()
    sid = lib.source.source_id
    original = Path(item.path)
    copies: list[SidecarCopy] = []
    entries: list[dict[str, Any]] = []
    for f in [_looked_at(f) for f in (_subtitles_of(item, lib) if files is None else files)]:
        if f.data is None:
            log.warning("packager.library.sidecar_left_out", path=str(f.path), why=f.unread)
            continue
        n = len(entries) + 1
        draft = folder / f".copy-{n}"
        with open(draft, "xb") as out:
            out.write(f.data)
        entry = _sidecar_entry(sid, n, draft, f)
        name = entry["file"].rsplit("/", 1)[1]
        if os.path.lexists(folder / name):
            raise PackageError(f"two subtitle files would be copied as {name}")
        os.rename(draft, folder / name)
        copies.append(SidecarCopy(name=name, path=f.path, sha256=entry["sha256"]))
        entries.append(entry)
    doc, probe_bytes = records.source_record(lib, original, fixity, probe, entries, now)
    record = rec.json_bytes(doc)
    (folder / records.PROBE_FILE).write_bytes(probe_bytes)
    (folder / records.SOURCE_RECORD).write_bytes(record)
    sums, _ = rec.checksums([
        rec.record_entry(records.SOURCE_RECORD, record),
        rec.record_entry(records.PROBE_FILE, probe_bytes),
        *((c.name, e["sha256"].removeprefix("sha256:"), e["sizeBytes"])
          for c, e in zip(copies, entries, strict=True)),
    ])
    (folder / SUMS).write_bytes(sums)
    return doc, copies


def _recorded_source(sdir: Path, source_id: str) -> tuple[dict[str, Any], list[SidecarCopy]]:
    """A source record in place already (an earlier version of the same
    original wrote it): its source.json, and the copies of subtitle files
    it holds (one written before the record logic kept only those may name
    others, which are no subtitle's)."""
    try:
        doc = json.loads(_bytes_of(sdir / records.SOURCE_RECORD))
    except (OSError, ValueError) as e:
        if isinstance(e, OSError):              # a storage that fails says nothing of it
            _blame(f"sources/{source_id} can't be read", e.strerror or "",
                   sdir / records.SOURCE_RECORD)
        raise PackageError(f"sources/{source_id} is recorded, but its source.json can't be "
                           f"read: {e}") from e
    if not isinstance(doc, dict) or doc.get("sourceId") != source_id:
        raise PackageError(f"sources/{source_id} holds the record of another source")
    prefix = f"sources/{source_id}/"
    copies = []
    for e in doc.get("sidecars") or []:
        file = e.get("file") if isinstance(e, dict) else None
        if isinstance(file, str) and file.startswith(prefix) and e.get("kind") == "subtitle":
            copies.append(SidecarCopy(name=file[len(prefix):], path=sdir / file[len(prefix):],
                                      sha256=str(e.get("sha256") or "")))
    return doc, copies


def _completion(folder: Path, lib: ItemLibrary, files: list[_SubtitleFile]) -> _Source:
    """The source record in place, and in `folder` what it lacks: the copy
    of every subtitle file beside the original that the run read and it
    keeps none of, numbered on from its own, the record that lists them and
    the checksums over it. A file in the title's own folder is not one that
    came with the original (a copy here, or one attached to a version). A
    record that lacks nothing is as it is, and `folder` is not made. One
    whose checksums are of it as it was before copies were added to it — a
    run that died between the two — gets the checksums again. Any other that
    fails its checksums, its own or those of a file they list, gets nothing
    written over it: PackageError, or _Moved where the record changed while
    it was read."""
    sdir, sid = Path(lib.source.record_dir), lib.source.source_id
    record, copies = _recorded_source(sdir, sid)
    read = _as_it_is(sdir)
    data = read[0]
    if json.loads(data) != record:
        raise _Moved(f"sources/{sid} changed while it was read")
    try:
        listed, bad = _listed(sdir)
    except OSError as e:
        _blame(f"sources/{sid} can't be read", e.strerror or "", sdir / SUMS)
        raise
    said = listed.get(records.SOURCE_RECORD)
    sidecars = list(record.get("sidecars") or [])
    holds = not bad and said == rec.sha_bytes(data).removeprefix("sha256:")
    cut_short = not holds and not bad and any(
        said == rec.sha_bytes(rec.json_bytes({**record, "sidecars": sidecars[:k]}))
        .removeprefix("sha256:") for k in range(len(sidecars)))
    lacking = _lacking(Path(lib.item_dir), files, copies)
    if not lacking and not cut_short:
        return _Source(record, copies, new=False)
    if not holds and not cut_short:
        if _as_it_is(sdir) != read:
            raise _Moved(f"sources/{sid} changed while it was read")
        raise PackageError(f"sources/{sid} fails its checksums: it is not completed")
    # The files are small — a record's subtitle copies and its probe — and a
    # damaged one must not be listed as whole again.
    for name, digest in listed.items():
        if name != records.SOURCE_RECORD and _digest_at(sdir / name) != f"sha256:{digest}":
            raise PackageError(f"sources/{sid} holds {name} with other bytes than its checksums "
                               f"say, or not at all: it is not completed")
    folder.mkdir()
    added: list[str] = []
    n = len(sidecars)
    for f in lacking:
        draft = folder / ".copy"
        draft.write_bytes(f.data)
        digest = rec.sha_bytes(f.data)
        while True:
            n += 1
            entry = _sidecar_entry(sid, n, draft, f)
            name = entry["file"].rsplit("/", 1)[1]
            # Never over another file; one with these bytes is this copy, put
            # there by a run that died.
            if entry["file"] in {e.get("file") for e in sidecars}:
                continue
            if _digest_at(sdir / name) in (None, digest):
                break
        os.rename(draft, folder / name)
        added.append(name)
        sidecars.append(entry)
        copies.append(SidecarCopy(name=name, path=sdir / name, sha256=entry["sha256"]))
    doc = {**record, "sidecars": sidecars}
    body = rec.json_bytes(doc)
    (folder / records.SOURCE_RECORD).write_bytes(body)
    listed[records.SOURCE_RECORD] = rec.sha_bytes(body).removeprefix("sha256:")
    for e in sidecars:
        name = str(e.get("file") or "").rsplit("/", 1)[-1]
        if name in listed:
            continue
        digest = str(e.get("sha256") or "")
        if name not in added and _digest_at(sdir / name) != digest:
            raise PackageError(f"sources/{sid} holds {name} with other bytes than its record says: "
                               f"it is not completed")
        listed[name] = digest.removeprefix("sha256:")
    sums, _ = rec.checksums([(name, digest, 0) for name, digest in listed.items()])
    (folder / SUMS).write_bytes(sums)
    return _Source(doc, copies, new=False, added=tuple(added), completes=True, read=read)


def _lacking(item_dir: Path, files: list[_SubtitleFile],
             copies: list[SidecarCopy]) -> list[_SubtitleFile]:
    """The subtitle files the run read, but those in the title's folder, that
    the source record keeps no copy of, each copy one file's (_known_as)."""
    taken: set[int] = set()
    lacking = []
    for f in files:
        if f.data is None or f.path.is_relative_to(item_dir):
            continue
        i = _known_as(f, copies, taken)
        if i is None:
            lacking.append(f)
        else:
            taken.add(i)
    return lacking


def _known_as(f: _SubtitleFile, copies: list[SidecarCopy], taken: set[int]) -> int | None:
    """Which of the copies not taken yet a subtitle file is: the one it is,
    or was copied from, by its path, else — in order — one of its bytes;
    None when it is none of them. Names say nothing: the library gives a
    copy a name of its own."""
    i = next((i for i, c in enumerate(copies) if i not in taken and c.path == f.path), None)
    if i is None and f.data is not None:
        digest = rec.sha_bytes(f.data)
        i = next((i for i, c in enumerate(copies) if i not in taken and c.sha256 == digest), None)
    return i


def _copies_of(files: dict[str, Any], copies: list[SidecarCopy]) -> dict[str, SidecarCopy]:
    """The copy of the subtitle file each subtitle made from one (by its id;
    `files` is Built.from_files) is: the copy it is, or was copied from, by
    its path — a copy this run made, or a recorded one the catalog names
    itself — else, in order, a copy of the same bytes (_known_as). Each
    copy is one file's."""
    out: dict[str, SidecarCopy] = {}
    taken: set[int] = set()
    for sub_id, f in sorted(files.items(), key=lambda kv: int(kv[0].removeprefix("sub"))):
        i = _known_as(f, copies, taken)
        if i is not None:
            taken.add(i)
            out[sub_id] = copies[i]
    return out


def _subtitles_of(item: ClaimedItem, lib: ItemLibrary,
                  outside: list[str] | None = None) -> list[_SubtitleFile]:
    """The subtitle files of the item's record a run takes: beside the
    original, or in its source record's folder, which keeps a copy of each
    that came with it — where they are once the original is in a version
    folder. `outside` given gets the names of those it does not take."""
    return _subtitle_files(item.subtitle_files, Path(item.path), (Path(lib.source.record_dir),),
                           outside)


def _for_a_finished_version(item: ClaimedItem, lib: ItemLibrary) -> list[_SubtitleFile]:
    """The subtitle files of the item's record for a package that is built
    already: each with its bytes where one read gets them, for the handover
    to tell which copy it is. The package needs none of them, so none is
    waited for and none fails the run."""
    out = []
    for f in _subtitles_of(item, lib):
        try:
            f = _read_subtitle(f)
        except OSError as e:
            log.warning("packager.library.sidecar_not_read", path=str(f.path), why=e.strerror)
        out.append(f)
    return out


def _handover(
    files: list[_SubtitleFile], package: dict[str, Any], copies: list[SidecarCopy],
    source_id: str,
) -> list[dict[str, Any]]:
    """The handover's sidecars: each subtitle file the catalog named (by
    its id) mapped to the rendition made from it, by the package's
    fromSidecar and the copy it names (contract section 2.5): the file the
    copy is, or was copied from, by its path, else, in order, one of the
    copy's bytes."""
    copy_of = {f"sources/{source_id}/{c.name}": c for c in copies}
    digests = [rec.sha_bytes(f.data) if f.data is not None else None for f in files]
    taken: set[int] = set()
    out = []
    for s in package.get("subtitles") or []:
        c = copy_of.get(s.get("fromSidecar"))
        if c is None:
            continue
        i = next((i for i, f in enumerate(files) if i not in taken and f.path == c.path), None)
        if i is None and c.sha256:
            i = next((i for i in range(len(files)) if i not in taken and digests[i] == c.sha256),
                     None)
        if i is None:
            continue
        taken.add(i)
        if files[i].asset_id:
            out.append({"subtitleAssetId": files[i].asset_id, "rendition": s["id"],
                        "path": s["path"]})
    return out


def _done_over_a_whole_record(version_id: str, sdir: Path) -> None:
    """Before a version in place already is said to be done: its source
    record is whole. Looked at again a few times, since another run may be
    between its two lists."""
    for _ in range(_COMPLETIONS - 1):
        if _source_fault(sdir) is None:
            return
        _waits(sdir)
    if (fault := _source_fault(sdir)) is not None:
        raise PackageError(f"the source of versions/{version_id}, sources/{sdir.name}, "
                           f"is not whole: {fault}", reasons.NOT_WHOLE)


def _version_there(item: ClaimedItem, files: list[_SubtitleFile]) -> Placed:
    """The version folder in place already: reported again as it is when
    it is whole and this version's, with the original a run renamed into
    it (_original_in), else the run fails. Never written over."""
    lib = _library(item)
    vid, sid = lib.build.version_id, lib.source.source_id
    vdir = Path(lib.build.version_dir)
    problem = verify_chain(vdir, VERSION_RECORD)
    if problem is not None:
        raise PackageError(f"versions/{vid} is there but not a whole version ({problem}): "
                           f"a version folder is never written over", reasons.NOT_WHOLE)
    try:
        version = json.loads((vdir / VERSION_RECORD).read_text())
        body = (vdir / PACKAGE_RECORD).read_bytes()
        package = json.loads(body)
    except (OSError, ValueError) as e:
        raise PackageError(f"versions/{vid} can't be read: {e}") from e
    if version.get("versionId") != vid or sid not in (version.get("sourceIds") or []):
        raise PackageError(f"versions/{vid} holds the record of another version or source")
    original = _original_in(vdir, version, lib)
    sdir = Path(lib.source.record_dir)
    if not _summed(sdir):
        raise PackageError(f"versions/{vid} is there, but its source sources/{sid} is not")
    _source, copies = _recorded_source(sdir, sid)
    _done_over_a_whole_record(vid, sdir)
    log.info("packager.library.reported_again", item_id=item.id, version_id=vid,
             package_id=package.get("packageId"))
    return Placed(vdir, body, package, _handover(files, package, copies, sid), reported_again=True,
                  original=original)


def _original_in(vdir: Path, version: dict[str, Any], lib: ItemLibrary) -> Path | None:
    """The original a run renamed into a version folder in place: None
    for a mode that renames none, and for a version whose record keeps no
    original by the name the worker record gives it (one placed before the
    modes, whose original stayed at its arrival); else there, and the file
    the catalog recorded, or the run fails."""
    name = lib.build.original_name
    keeps = version.get("originalFiles")
    if name is None or not isinstance(keeps, list) or name not in keeps:
        return None
    path = vdir / name
    if path.is_symlink() or not path.is_file():
        raise PackageError(f"versions/{lib.build.version_id} keeps its original {name}, "
                           f"which is not there")
    _check_original(path, lib.source.size_bytes, lib.source.qh1, "the original")
    return path


def original_at(item: ClaimedItem) -> str:
    """Where a run finds the item's original: where the worker record says
    (its path) — or, for a run whose mode renames it into the version
    folder, there, once that folder is in the record (a run whose handover
    was lost)."""
    lib = _library(item)
    if lib.build.original_name is not None:
        moved = Path(lib.build.version_dir) / lib.build.original_name
        if moved.is_file():
            return str(moved)
    return item.path


def version_payload(lib: ItemLibrary, placed: Placed, source: dict[str, Any]) -> dict[str, Any]:
    """POST /api/items/{id}/packaging-complete, v2 (contract section 2.5),
    with the original's place in the version folder ({path, name}) when the
    run renamed it there: the catalog moves the item's path to it as it
    records the version. A version taken in (takenIn) names no package:
    the catalog records it without one, and the item plays from its
    original. The places are this container's: where the record held names, the
    hand-over writes them as the catalog spells them (packaging_complete_v2)."""
    if placed.package is None:
        payload: dict[str, Any] = {
            "layout": "v2",
            "versionId": lib.build.version_id, "versionDir": lib.build.version_dir,
            "sourceId": lib.source.source_id, "sourceRecorded": True,
            "takenIn": True,
            "sidecars": [],
            "source": source,
        }
    else:
        payload = {
            "layout": "v2",
            "versionId": lib.build.version_id, "packageId": placed.package.get("packageId"),
            "versionDir": lib.build.version_dir,
            "complete": placed.complete,
            "sourceId": lib.source.source_id, "sourceRecorded": True,
            "package": placed.package,
            "sidecars": placed.sidecars,
            "source": source,
        }
    if placed.original is not None:
        payload["original"] = {
            "path": str(placed.original),
            "name": placed.original.name}
    return payload


# ---------------------------------------------------------------- takein

def take_in(item: ClaimedItem, *, gone: Callable[[], bool] = lambda: False) -> Placed:
    """Take an item's original into a version folder of its own, with no
    package (build mode takein), in package_version's steps but those of
    the package: the staging folder; the source record in
    <stagingDir>/source/ unless the source is recorded already;
    version.json in <stagingDir>/version/; the source renamed into the
    record, the original into the staged version folder, last, under the
    name the worker record gives it, and that folder into the record.

    A version taken in has no chain — no checksums.sha256, no
    package.json, no .complete: nothing covers its version.json until a
    package is added to it, and the original's fixity is its source
    record's. A version folder already there as a takein leaves it is the
    work of a run whose handover was lost, and is reported again; any
    other fails the run, and is never written over. `gone`, and the
    subtitle files: as package_version's."""
    lib = _library(item)
    if lib.build.mode != TAKEIN:
        raise PackageError(f"the worker record's build mode is {lib.build.mode!r}, not takein")
    vdir = Path(lib.build.version_dir)
    sdir = Path(lib.source.record_dir)
    staging = Path(lib.build.staging_dir)
    if not restore_original(staging):
        raise PackageError(kept(staging))
    if os.path.lexists(vdir):
        return _taken_in_there(item)
    outside: list[str] = []
    files = [_looked_at(f) for f in _subtitles_of(item, lib, outside)]
    if os.path.lexists(sdir) and not _summed(sdir):
        raise PackageError(_unfinished(lib))
    original = Path(item.path)
    _at_its_arrival(original, lib)
    _named_as_its_source_names_it(item, lib)
    fixity = _check_original(original, lib.source.size_bytes, lib.source.qh1, "the original")
    open_staging(staging, _run(lib, None))
    try:
        (staging / "version").mkdir()
        probe = records.probe_original(original)
        now = utc_now()

        def record() -> Placed:
            of = _source_of(item, lib, files, staging, probe, fixity, now)
            (staging / "version" / VERSION_RECORD).write_bytes(
                rec.json_bytes(records.version_record(lib, of.record, probe, now)))
            note_missing(staging, None, lacking({
                "subs_left_out": outside,
                "subs_missing": [f.path.name for f in files if f.gone]}))
            if not _into_the_record(item, lib, staging, of, gone):
                note_missing(staging, None)       # another run's version
                return _taken_in_there(item)
            log.info("packager.library.taken_in", item_id=item.id,
                     version_id=lib.build.version_id, source_recorded_now=of.new,
                     original=lib.build.original_name)
            return Placed(vdir, None, None, [], original=vdir / str(lib.build.original_name))

        return _again_while_moved(item, staging, record)
    except Exception as e:
        note_room(e)
        remove_staging(staging)
        raise


def _taken_in_there(item: ClaimedItem) -> Placed:
    """A version folder in place already, for a takein: reported again as
    it is when it holds this version's record and the original it keeps,
    the file the catalog recorded, and nothing else but the subtitles the
    catalog attached to the version since (a subs/ of them alone); else the
    run fails. Never written over."""
    lib = _library(item)
    vid, sid = lib.build.version_id, lib.source.source_id
    vdir = Path(lib.build.version_dir)
    try:
        version = json.loads((vdir / VERSION_RECORD).read_text())
        entries = sorted(os.listdir(vdir))
    except (OSError, ValueError) as e:
        raise PackageError(f"versions/{vid} is there but can't be read: {e}") from e
    if not isinstance(version, dict) or version.get("versionId") != vid \
            or sid not in (version.get("sourceIds") or []):
        raise PackageError(f"versions/{vid} holds the record of another version or source")
    kept = [n for n in entries if not (n == SUBS and _attached_only(vdir / n))]
    if kept != sorted([VERSION_RECORD, str(lib.build.original_name)]):
        raise PackageError(f"versions/{vid} is there but not the version a takein leaves "
                           f"(it holds {', '.join(entries) or 'nothing'}): a version folder "
                           f"is never written over")
    original = _original_in(vdir, version, lib)
    if original is None:
        raise PackageError(f"versions/{vid} keeps no original {lib.build.original_name}: a "
                           f"version folder is never written over")
    if not _summed(Path(lib.source.record_dir)):
        raise PackageError(f"versions/{vid} is there, but its source sources/{sid} is not")
    _done_over_a_whole_record(vid, Path(lib.source.record_dir))
    log.info("packager.library.reported_again", item_id=item.id, version_id=vid, taken_in=True)
    return Placed(vdir, None, None, [], reported_again=True, original=original)


# ---------------------------------------------------------------- extras

def package_extra(
    extra: ClaimedExtra, inputs: PackageInputs, *, options: PackageOptions,
    language_whitelist: list[str] | None = None, keep_original_if_single: bool = True,
    track_languages: list[dict[str, Any]] | None = None, handoff: str | None = None,
    gone: Callable[[], bool] = lambda: False,
) -> Placed:
    """Package an extra whose worker record carries a library block into
    its title's extras/<extraId>/ (contract section 6), as a version is:
    built in <stagingDir>/extra/ — extra.json, the package, the chain —
    and renamed into place in one step. It keeps no original: extra.json
    names the file it was made from in packagedFrom. A folder there already
    and whole is reported again; one that isn't fails the run. `handoff` is
    the inputs' handoff_id, which the staging folder keeps (run_of). `gone`,
    asked right before the rename, is whether the extra was removed
    meanwhile: then nothing is put there and the staging folder goes
    (TitleGone)."""
    lib = _extra_library(extra)
    xdir, staging = Path(lib.extra_dir), Path(lib.staging_dir)
    if os.path.lexists(xdir):
        return _extra_there(extra)
    original = Path(extra.path)
    named = lib.original or {}
    fixity = _check_original(original, named.get("sizeBytes"), named.get("qh1"),
                             "the extra's file")
    open_staging(staging, {"handoff": handoff})
    try:
        xstage = staging / "extra"
        xstage.mkdir()
        built = build_package(
            extra.id, extra.path, "extra", xstage, inputs=inputs, options=options,
            language_whitelist=language_whitelist,
            keep_original_if_single=keep_original_if_single, title=extra.title,
            track_languages=track_languages, trickplay=False, codecs=HEVC_ONLY)
        probe = records.probe_original(original)
        now = utc_now()
        doc = records.extra_record(extra.id, lib, original, str(named.get("name") or original.name),
                                   fixity, probe, now)
        record = rec.json_bytes(doc)
        (xstage / EXTRA_RECORD).write_bytes(record)
        peak = rec.peak_bandwidth(str(xstage), built.manifest["hls"]["master"])
        package_id = str(uuid.uuid4())
        body = close_chain(xstage, EXTRA_RECORD, record, rec.EXTRA_DIRS, lambda listed:
                           records.package_record(package_id, built, listed, doc, probe, {},
                                                  peak, now))
        package = json.loads(body)
        _verify_staged(xstage, package)
        problem = verify_chain(xstage, EXTRA_RECORD, rec.EXTRA_DIRS)
        if problem is not None:
            raise PackageError(f"the staged extra is not whole: {problem}", reasons.NOT_WHOLE)
        note_missing(staging, built.missing, built.lacks)
        if gone():
            raise TitleGone(extra.id)
        storage.flush(xstage)
        if not place(xstage, xdir):
            note_missing(staging, None)       # another run's extra
            return _extra_there(extra)
    except Exception as e:
        note_room(e)
        remove_staging(staging)
        raise
    log.info("packager.library.extra", extra_id=extra.id, package_id=package_id,
             files=package["checksums"]["files"], bytes=package["checksums"]["bytes"])
    return Placed(xdir, body, package, [], stereo=built.stereo)


def _extra_library(extra: ClaimedExtra) -> ExtraLibrary:
    if extra.library is None:
        raise PackageError("the worker record has no library block")
    return extra.library


def _extra_there(extra: ClaimedExtra) -> Placed:
    lib = _extra_library(extra)
    xdir = Path(lib.extra_dir)
    problem = verify_chain(xdir, EXTRA_RECORD, rec.EXTRA_DIRS)
    if problem is not None:
        raise PackageError(f"extras/{extra.id} is there but not a whole extra ({problem}): "
                           f"an extra's folder is never written over", reasons.NOT_WHOLE)
    try:
        doc = json.loads((xdir / EXTRA_RECORD).read_text())
        body = (xdir / PACKAGE_RECORD).read_bytes()
        package = json.loads(body)
    except (OSError, ValueError) as e:
        raise PackageError(f"extras/{extra.id} can't be read: {e}") from e
    if doc.get("extraId") != extra.id:
        raise PackageError(f"extras/{extra.id} holds the record of another extra")
    log.info("packager.library.extra_reported_again", extra_id=extra.id,
             package_id=package.get("packageId"))
    return Placed(xdir, body, package, [], reported_again=True)


def extra_payload(
    extra_id: str, lib: ExtraLibrary, placed: Placed, source: dict[str, Any],
) -> dict[str, Any]:
    """POST /api/extras/{id}/packaging-complete, v2 (contract section 2.6)."""
    return {
        "layout": "v2", "extraId": extra_id, "extraDir": lib.extra_dir,
        "packageId": placed.package.get("packageId"), "complete": placed.complete,
        "package": placed.package, "source": source,
    }


def finish(staging_dir: str, inbox: Path | None = None, handoff: str | None = None) -> None:
    """Once the catalog has recorded the package and the step: the run's
    staging folder (its sentinel is all that is left there) and the
    transcoder's handoff go (drop_handoff). Best effort. The handoff goes
    first: while the sentinel names it, the next start ends what a crash cut
    short (worker._finish_deleting). Then the sentinel, by itself: in a
    folder that can't be removed it would pass the next run asked for, of
    the same handoff or of none, for this one (recorded_run), and nothing
    would be packaged. What the package lacks is what the sentinel of the
    run that built it says (missing_of)."""
    # An extra's note has no mode: its next start only acks, and ends nothing.
    drop_handoff(inbox, handoff, missing_of(Path(staging_dir)),
                 named="mode" in (run_of(Path(staging_dir)) or {}))
    sentinel = Path(staging_dir) / SENTINEL
    try:
        storage.ensure()
        sentinel.unlink(missing_ok=True)
    except OSError as e:
        log.warning("packager.staging.sentinel_left", dir=str(staging_dir), error=str(e)[:200])
    remove_staging(Path(staging_dir))


def drop_handoff(
    inbox: Path | None, handoff: str | None, missing: list[str] | None, *, named: bool = False,
) -> None:
    """Remove the handoff a run packaged, once the catalog has recorded the
    package and the step: the one it read (its handoff_id) and no other. An
    inbox that holds another by now, or none (the transcoder empties it, and
    writes renditions.json last), is a newer encode's, and stays. So does
    one that nothing says was packaged (UNREADABLE), and one whose package
    lacks a rendition it lists (`missing`, packager.Built.missing), or where
    nothing says that it lacks none (None): the handoff is then the only
    place the rendition may still be had from. The one place the packager
    deletes a handoff. Best effort: the
    transcoder empties an inbox before it writes to it. `named`: a sentinel
    names the handoff, so the file that tells which it is goes last, and a
    crash in between leaves an inbox the next start still knows. Without one
    nothing ends that delete, and the file goes first."""
    if inbox is None or handoff is None:
        return
    if handoff == UNREADABLE:
        log.warning("packager.inbox.kept", dir=str(inbox),
                    why="nothing says it is the handoff that was packaged")
    elif handoff_id(inbox) != handoff:
        log.warning("packager.inbox.kept", dir=str(inbox), why="not the handoff that was packaged")
    elif missing is None:
        log.warning("packager.inbox.kept", dir=str(inbox),
                    why="nothing says the package holds every rendition it lists")
    elif missing:
        log.warning("packager.inbox.kept", dir=str(inbox),
                    why="the package lacks renditions it lists", missing=missing)
    elif not (_remove_named(inbox) if named else _remove_unnamed(inbox)):
        log.warning("packager.inbox.cleanup_failed", dir=str(inbox))


def _remove_unnamed(inbox: Path) -> bool:
    """Remove an inbox no sentinel names, what makes it a handoff first: a
    crash in between leaves none, or one that is refused, never one that
    passes for whole with a rendition missing. prepared.mkv goes before
    renditions.json: alone, it is a handoff of its own."""
    return all(_remove(inbox / name) for name in (PREPARED_FILE, CONTRACT_FILE)
               if os.path.lexists(inbox / name)) and _remove(inbox)


def _remove_named(inbox: Path) -> bool:
    """Remove an inbox, the file that tells which handoff it is last. That
    one goes even where another can't: a handoff that lacks a rendition must
    not be packaged again as a whole one."""
    last = _handoff_file(inbox)
    try:
        beside = [p for p in inbox.iterdir() if p != last]
    except OSError as e:
        log.warning("packager.remove_failed", path=str(inbox), error=str(e)[:200])
        return False
    for path in (*beside, last):
        _remove(path)
    return _remove(inbox)


# ---------------------------------------------------------------- inputs

def has_handoff(inbox: Path) -> bool:
    return (inbox / CONTRACT_FILE).is_file() or (inbox / PREPARED_FILE).is_file()


def _handoff_file(inbox: Path) -> Path:
    """The file that makes an inbox a handoff, the last one written."""
    contract = inbox / CONTRACT_FILE
    return contract if contract.is_file() else inbox / PREPARED_FILE


# What handoff_id says where it can't tell.
UNREADABLE = "unreadable"


def handoff_id(inbox: Path) -> str | None:
    """What tells an inbox's handoff from the next one written there: when
    its last file was written and, of a renditions.json, what it says. None
    when the inbox holds none, UNREADABLE when it can't be read; either is
    looked at a second time (a share may be away for one look). No inode:
    some network file systems give an unchanged file another."""
    first = _look_for_handoff(inbox)
    if first not in (None, UNREADABLE):
        return first
    return _look_for_handoff(inbox) or first


def _look_for_handoff(inbox: Path) -> str | None:
    try:
        path = _handoff_file(inbox)      # raises too: ESTALE, EIO, EACCES
        st = path.stat()
        says = rec.sha_bytes(path.read_bytes()) if path.name == CONTRACT_FILE else st.st_size
    except FileNotFoundError:
        return None
    except OSError:
        return UNREADABLE
    return f"{path.name} {st.st_mtime_ns} {says}"


def _others(before: str | None, now: str | None) -> bool:
    """Whether two handoff_ids are known to be of two handoffs."""
    return before != now and UNREADABLE not in (before, now)


def encoded_again(handoffs: dict[Path, str | None]) -> bool | None:
    """Whether an inbox holds another handoff than when the run began, or
    none any more: the item is being encoded again, or was. None where that
    can't be told: a handoff that was read can't be found or read, and neither
    can the folder its inbox lies in, which no encode removes: the share is
    away."""
    again = False
    for inbox, before in handoffs.items():
        now = handoff_id(inbox)
        if before not in (None, UNREADABLE) and now in (None, UNREADABLE):    # it was there
            try:
                there = inbox.parent.is_dir()
            except OSError:
                there = False
            if not there:
                return None
            now = handoff_id(inbox)       # a share away for that one look is back
        again = again or _others(before, now)
    return again


def check_seen(inputs: PackageInputs, inbox: Path | None,
               handoffs: dict[Path, str | None]) -> None:
    """Raise NotReady where the inputs, out of `inbox`, are not of the handoff
    the look before them saw: of the first inbox that held one (the package
    store's is left out where it was passed over). One of the two looks
    missed what is there; neither the original nor another file is
    packaged in its place."""
    for place, seen in list(handoffs.items())[:1 if inputs.passed_over else None]:
        if seen is None:
            continue
        if place != inbox or inputs.kind == "original" \
                or (seen.startswith(CONTRACT_FILE) and inputs.kind != "contract"):
            raise NotReady(f"the handoff in {place} can't be read", moment=True)
        return


def handoff(inbox_dir: str, legacy_inbox: Path, original: str,
            remedy: str = REENCODE) -> tuple[PackageInputs, Path | None]:
    """The inputs of a v2 run and the inbox they came from: the
    transcoder's handoff in the record's inbox; else one it left in the
    package store's inbox (legacy_inbox) for a transcode that finished
    before the layout switched; else the original (None). Raises
    renditions.ContractError for a handoff that can't be used.

    One in legacy_inbox made from another file is passed over, as if there
    were none (the inputs say so: passed_over): the transcoder clears the
    record's inbox only, so refused it would be refused for ever."""
    record = Path(inbox_dir)
    if has_handoff(record):
        return resolve_inputs(record, original, remedy), record
    if not has_handoff(legacy_inbox):
        return resolve_inputs(record, original), None
    log.info("packager.library.legacy_handoff", inbox=str(legacy_inbox))
    try:
        return resolve_inputs(legacy_inbox, original, remedy), legacy_inbox
    except OtherFileError as e:
        log.warning("packager.library.legacy_handoff_passed_over", inbox=str(legacy_inbox),
                    why=e.differs)
        return replace(resolve_inputs(record, original), passed_over=e.differs), None
