"""Give the finished packages of a library the numbers a new one is written with.

Usage:
  python -m packager.finished_numbers LIBRARY [--apply] [--items ID[,ID…]]

A package written before the packager measured its files says nothing of when
its renditions start, how many pictures they show and how many lines its
subtitles have, and the deletion gate keeps its original. All of it is in the
files the package has, so nothing is encoded again: they are read
(measured.py), and package.json is written once more with those numbers added,
nothing else of it changed, and then .complete, which names it.

Nothing starts this but a person: no worker, no setting and no job runs it.
Without --apply it reads and says what it would write, and writes nothing.
--items narrows it to those items' versions. An extra keeps no original, so
extras are passed over.

Only a package that is whole and current is taken: its chain holds
(.complete, package.json, checksums.sha256, the files), its state is complete,
its checksums are not pending. Every file read whole is held to its checksum.
A number the package has already stays; where the measured one is another, or a
file is not the one its checksum names, the package is a conflict: reported,
and left as it is. What can't be measured is left out, and said.

Each write is journaled first under LIBRARY/.work/migration/package-numbers/
(numbers.jsonl, and under before/ the package.json and the .complete it
replaced). Each file is put in place in one step, so a run that is stopped
leaves the old record whole, or, between the two renames, a .complete that
doesn't name its package.json: such a package counts as unfinished, its
original stays, and the next run with --apply finishes it by the journal,
which says which package.json it wrote. One run at a time writes: a lock
beside the journal keeps a second out. Running it again changes nothing."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import libv2_records as rec
from . import measured

PACKAGE, COMPLETE, SUMS = "package.json", ".complete", "checksums.sha256"
JOURNAL = Path(".work", "migration", "package-numbers")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class Conflict(Exception):
    """A package that gets no numbers, and why."""


def version_folders(root: Path) -> Iterator[Path]:
    """Every version folder of a library: its movies', its series' and their
    episodes', in order."""
    for kind in ("movies", "series"):
        for item in sorted((root / kind).glob("*/*")):
            for of in (item, *sorted((item / "episodes").glob("*"))):
                yield from (v for v in sorted((of / "versions").glob("*")) if v.is_dir())


def _json(data: bytes, what: str) -> dict[str, Any]:
    try:
        doc = json.loads(data)
    except ValueError as e:
        raise Conflict(f"{what} can't be read") from e
    if not isinstance(doc, dict):
        raise Conflict(f"{what} is no record")
    return doc


class _Whole:
    """The files of a version folder, each read whole held to its checksum."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.listed, bad = rec.read_sums(str(folder / SUMS))
        if bad:
            raise Conflict(f"{SUMS} can't be read")

    def __call__(self, path: Path) -> bytes:
        data = path.read_bytes()
        name = path.relative_to(self.folder).as_posix()
        if rec.sha_bytes(data) != f"sha256:{self.listed.get(name)}":
            raise Conflict(f"{name} is not the file its checksum names")
        return data


def _made(folder: Path, version: dict[str, Any], surround: dict[str, Any]) -> str:
    """How a surround rendition was made, by the source record of its version:
    the packager copies a 5.1 that is in the rendition's codec already and
    encodes a track of any other codec. "" where that doesn't tell it, or no
    record does: the start is then only told where both come to the same."""
    ids = version.get("sourceIds") or []
    if len(ids) != 1 or not _UUID.fullmatch(str(ids[0])):
        return ""
    source = folder.parent.parent / "sources" / ids[0]
    try:
        body = (source / "source.json").read_bytes()
        listed, _ = rec.read_sums(str(source / SUMS))
        if rec.sha_bytes(body) != f"sha256:{listed.get('source.json')}":
            return ""
        streams = json.loads(body)["streams"]
        stream = next(s for s in streams if s["index"] == surround["sourceStreamIndex"]
                      and s["type"] == "audio")
        had, has = rec.codec_family(stream["codec"]), rec.codec_family(surround["codec"])
        channels = stream["channels"]
    except (FileNotFoundError, ValueError, KeyError, TypeError, StopIteration):
        return ""
    if not had or has not in ("ac3", "eac3"):
        return ""
    if had != has:
        return measured.ENCODE
    return measured.COPY if channels == 6 else ""


def numbered(folder: Path) -> tuple[bytes, bytes, int, list[str]] | None:
    """package.json of a version folder as it is, as it would be with its
    numbers, how many were added, and what of it stays without one. None for a
    folder without a finished package, or one whose checksums are pending.
    Conflict for one that isn't whole, or whose numbers are others."""
    if not (folder / PACKAGE).is_file() or not (folder / COMPLETE).is_file():
        return None
    body = (folder / PACKAGE).read_bytes()
    package = _json(body, PACKAGE)
    if (package.get("checksums") or {}).get("pending") is True:
        return None
    problems = rec.chain_problems(str(folder), kept=_kept(folder))
    if problems:
        raise Conflict(problems[0])
    why = rec.package_standing(package, (folder / COMPLETE).read_text(), rec.sha_bytes(body),
                               rec.sha_file(str(folder / SUMS)))
    if why:
        raise Conflict(why)
    read = _Whole(folder)
    version = _json(read(folder / "version.json"), "version.json")
    added, without = 0, []
    try:
        for entry, found in measured.numbers(package, folder, read=read,
                                             mode=lambda a: _made(folder, version, a)):
            name = str(entry.get("dir") or entry.get("path"))
            for key, number in found.items():
                if key in entry and entry[key] != number:
                    raise Conflict(f"{name} says {key} {entry[key]!r}, and has {number}")
                added += key not in entry
            entry.update(found)
            if missing := [k for k in _asked(entry, name) if k not in entry]:
                without.append(f"{name}: {', '.join(missing)}")
    except (KeyError, TypeError, AttributeError) as e:
        raise Conflict(f"{PACKAGE} can't be read: {type(e).__name__}") from e
    return body, rec.json_bytes(package) if added else body, added, without


def _asked(entry: dict[str, Any], name: str) -> tuple[str, ...]:
    """The numbers an entry of a package record has when all could be told."""
    if "dir" in entry:
        return ("startMs", "pictures") if "width" in entry else ("startMs",)
    text = entry.get("format") == "webvtt" or entry.get("format") in rec.STYLED_FORMATS
    return ("cues", "emptyCues") if text else ("cues",)


def _kept(folder: Path) -> list[str]:
    """The originals a version keeps in its folder that its checksums list."""
    try:
        names = json.loads((folder / "version.json").read_bytes()).get("originalFiles") or []
        listed, _ = rec.read_sums(str(folder / SUMS))
    except (FileNotFoundError, ValueError, AttributeError):
        return []
    return [n for n in names if n in listed]


def _put(path: Path, data: bytes, over: tuple[str, str] | None = None) -> None:
    """`data` at `path`, in one step, on the disk before it is there. `over`:
    only where the folder's package.json has this hash and its .complete names
    that one still, looked at right before the step; else Conflict, and
    another writer's record stays."""
    new = path.with_name(path.name + ".tmp")
    with new.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if over is not None and _stands(path.parent) != over:
        new.unlink()
        raise Conflict("its record was written again meanwhile")
    os.replace(new, path)


def _stands(folder: Path) -> tuple[str, str]:
    """The hash of a folder's package.json, and the one its .complete names;
    "" twice where one of them is gone."""
    try:
        return (rec.sha_bytes((folder / PACKAGE).read_bytes()),
                (folder / COMPLETE).read_text().strip())
    except FileNotFoundError:
        return "", ""


class Journal:
    """What this tool wrote, under the library's work tree."""

    def __init__(self, root: Path) -> None:
        self.root, self.dir = root, root / JOURNAL
        self.file = self.dir / "numbers.jsonl"

    @contextmanager
    def alone(self) -> Iterator[None]:
        """The one run that writes. SystemExit where another has the lock, or
        where the file system gives none: two would not know of each other."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "lock").open("a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit("another run is writing numbers into this library")
            except OSError as e:
                sys.exit(f"the library's file system gives no lock ({e.strerror}): nothing written")
            yield

    def lines(self) -> list[dict[str, Any]]:
        if not self.file.is_file():
            return []
        out = []
        for line in self.file.read_text("utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:      # cut short with its run: nothing was written after it
                continue
        return [e for e in out if isinstance(e, dict)]

    def add(self, **entry: str) -> None:
        cut = self.file.is_file() and not self.file.read_bytes().endswith(b"\n")
        with self.file.open("a", encoding="utf-8") as f:
            at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            f.write(("\n" if cut else "") + json.dumps({"at": at, **entry}, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def keep(self, rel: str, name: str, digest: str) -> None:
        """A copy of what is about to be replaced, by its hash's first digits."""
        kept = self.dir / "before" / rel / f"{digest.removeprefix('sha256:')[:16]}{name}"
        if not kept.exists():
            kept.parent.mkdir(parents=True, exist_ok=True)
            _put(kept, (self.root / rel / name).read_bytes())

    def finish(self) -> list[str]:
        """Close what an earlier run left between its two renames: a folder
        whose package.json is the one the journal says it wrote, and whose
        .complete still names the one before."""
        last: dict[str, dict[str, Any]] = {}
        for e in self.lines():
            last[str(e.get("dir"))] = e
        finished = []
        for rel, e in last.items():
            if e.get("op") != "write":
                continue
            folder, was, now = self.root / rel, str(e.get("before")), str(e.get("after"))
            if _stands(folder) == (now, was):
                try:
                    _put(folder / COMPLETE, (now + "\n").encode(), over=(now, was))
                except Conflict:
                    continue
                finished.append(rel)
            elif _stands(folder) != (now, now):
                continue
            self.add(op="written", dir=rel, after=now)
        return finished


def write(journal: Journal, folder: Path, before: bytes, after: bytes) -> None:
    """Put a package's new record in place, then the .complete that names it,
    unless the folder's record is another by now."""
    rel = folder.relative_to(journal.root).as_posix()
    was, now = rec.sha_bytes(before), rec.sha_bytes(after)
    journal.keep(rel, PACKAGE, was)
    journal.keep(rel, COMPLETE, was)
    journal.add(op="write", dir=rel, before=was, after=now)
    _put(folder / PACKAGE, after, over=(was, was))
    _put(folder / COMPLETE, rec.complete(after), over=(now, was))
    journal.add(op="written", dir=rel, after=now)


def run(root: Path, *, apply: bool = False, items: frozenset[str] = frozenset()) -> int:
    """Go through the library; how many packages were conflicts."""
    journal = Journal(root)
    if apply:
        for rel in journal.finish():
            print(f"finished {rel}: its .complete names the record an earlier run wrote")
    seen = given = conflicts = 0
    for folder in version_folders(root):
        rel = folder.relative_to(root).as_posix()
        if items and folder.parent.parent.name not in items:
            continue
        try:
            found = numbered(folder)
            if found is None:
                continue
            seen += 1
            before, after, added, without = found
            if added and apply:
                write(journal, folder, before, after)
        except Conflict as e:
            conflicts += 1
            print(f"conflict {rel}: {e}")
            continue
        except OSError as e:
            conflicts += 1
            print(f"conflict {rel}: it can't be read or written: {e.strerror}")
            continue
        given += bool(added)
        if added or without:
            print(f"{'numbers' if apply else 'would'}  {rel}: {added} added"
                  + (f"; left out {'; '.join(without)}" if without else ""))
    print(f"{seen} finished package(s) read, {given} {'given' if apply else 'would get'} numbers, "
          f"{conflicts} conflict(s)" + ("" if apply else "; a dry run: --apply writes them"))
    return conflicts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").partition("\n\n")[0])
    ap.add_argument("library", type=Path)
    ap.add_argument("--apply", action="store_true", help="write the numbers (else a dry run)")
    ap.add_argument("--items", default="", help="comma-separated item ids: only their versions")
    a = ap.parse_args(argv)
    root = a.library.absolute()
    if not (root / "movies").is_dir() and not (root / "series").is_dir():
        sys.exit(f"{root} is no library")
    items = frozenset(i.strip() for i in a.items.split(",") if i.strip())
    if not a.apply:
        return 1 if run(root, items=items) else 0
    with Journal(root).alone():
        return 1 if run(root, apply=True, items=items) else 0


if __name__ == "__main__":
    sys.exit(main())
