"""The storage a title's folders are on, where the catalog keeps titles on
several (library v2).

The worker record then names it as library.storage; with one storage it
names none, and nothing here is asked. Such a storage is a network share
that may be away: an access to it then waits, with no error, until its
server is back. A run on one has a process of its own (apart.py), which can
be ended; here are the storage's mark, which says whether it is there, what
a run asks of it before it deletes, and what it flushes before it puts
something in place."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import mounts

# A storage's mark, at its top: {"platform", "storage", "name"}.
MARK = ".storage.json"
# How long a mark may take to answer.
MARK_SECONDS = 10.0
# Where the further volumes are mounted, each in a folder of its name.
VOLUMES = Path("/var/lib/katalog-volumes")

# What a title waits for, in the catalog's words.
WAITS_AWAY = "storage-away"
WAITS_NO_ROOM = "no-room"
WAITS = frozenset({WAITS_AWAY, WAITS_NO_ROOM})


class Waits(Exception):
    """The catalog answers that a title waits for its storage (a 503 with the
    reason): its step says so already, no attempt is counted, and the catalog
    sends the message again. Nothing is reported."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class NoRoom(Exception):
    """A write of a run failed for want of room, or by a quota, on its
    storage: what the run wrote is gone again, and its step waits."""


@dataclass(frozen=True)
class Storage:
    id: str
    name: str
    platform: str
    root: str

    def holds(self, path: str | os.PathLike[str]) -> bool:
        """Whether a path is on the storage, by its name alone."""
        return Path(os.path.normpath(path)).is_relative_to(self.root)


def parse(raw: Any) -> Storage:
    """library.storage of a worker record; ValueError where it can't be
    checked against a mark."""
    if not isinstance(raw, dict):
        raise ValueError("is not an object")
    said = {}
    for key in ("id", "name", "platform", "root"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"names no {key}")
        said[key] = value
    if not os.path.isabs(said["root"]) or os.path.normpath(said["root"]) != said["root"]:
        raise ValueError(f"root is not an absolute path: {said['root']!r}")
    return Storage(**said)


# The storage of the run of this process: set in a run's own process
# (apart.py), None everywhere else and with one storage.
current: Storage | None = None


def _read(root: str | os.PathLike[str]) -> tuple[Any, str | None]:
    """The mark at the top of `root`, and None; else why not: "" where none
    is there. The volume is asked for its room after it, which a share's
    client answers from no cache. Waits as long as the storage does."""
    try:
        doc = json.loads((Path(root) / MARK).read_bytes())
        os.statvfs(root)
    except (FileNotFoundError, NotADirectoryError):
        return None, ""
    except (OSError, ValueError) as e:
        return None, str(e)[:200]
    return doc, None


def mark_fault(storage: Storage) -> str | None:
    """None where the storage's own mark is there; else why not. Waits as
    long as the storage does: for a run's own process, which can be ended."""
    doc, why = _read(storage.root)
    if why == "":
        return "its mark is not there"
    if why is not None:
        return f"its mark can't be read: {why}"
    return None if _is_of(doc, storage) else OTHERS_MARK


OTHERS_MARK = "another storage's mark is in its place"


def _is_of(doc: Any, storage: Storage) -> bool:
    return isinstance(doc, dict) and doc.get("platform") == storage.platform \
        and doc.get("storage") == storage.id


class _Look:
    """One read of a mark, on a thread of its own, for as long as it takes."""

    def __init__(self, root: str) -> None:
        self.began = time.monotonic()
        self.done = threading.Event()
        self.doc: Any = None
        self.why: str | None = None
        threading.Thread(target=self._ask, args=(root,), daemon=True,
                         name="packager-mark").start()

    def _ask(self, root: str) -> None:
        self.doc, self.why = _read(root)
        if self.why is None and isinstance(self.doc, dict):
            _answers[root, str(self.doc.get("platform")),
                     str(self.doc.get("storage"))] = time.monotonic()
        self.done.set()


_looks: dict[str, _Look] = {}
_looks_lock = threading.Lock()
# When each mark was last read, however long that took: by the root it was
# found at, its platform and its storage.
_answers: dict[tuple[str, str, str], float] = {}

# What a look says that got no answer in time.
NO_ANSWER = "it does not answer"


def look(root: str | os.PathLike[str], limit: float | None = None) -> tuple[Any, str | None]:
    """_read with a limit, by a read begun after this call. While a read of a
    root is out, no other is begun: one that is over its limit is answered
    NO_ANSWER at once."""
    root = str(root)
    limit = MARK_SECONDS if limit is None else limit
    deadline = time.monotonic() + limit
    while True:
        with _looks_lock:
            asked = _looks.get(root)
            own = asked is None or asked.done.is_set()
            if asked is None or own:
                asked = _looks[root] = _Look(root)
        if not own and time.monotonic() - asked.began >= limit:
            return None, NO_ANSWER
        if not asked.done.wait(max(0.0, deadline - time.monotonic())):
            return None, NO_ANSWER
        if own:
            return asked.doc, asked.why
        if time.monotonic() >= deadline:
            return None, NO_ANSWER


def fault(storage: Storage, limit: float | None = None) -> str | None:
    """mark_fault with a limit (look): for whoever must go on."""
    doc, why = look(storage.root, limit)
    if why == "":
        return "its mark is not there"
    if why is not None:
        return why if why == NO_ANSWER else f"its mark can't be read: {why}"
    return None if _is_of(doc, storage) else OTHERS_MARK


def answered(storage: Storage) -> float | None:
    """When the storage last answered with its own mark, in time or not
    (time.monotonic); None where it never has."""
    return _answers.get((storage.root, storage.platform, storage.id))


def place(name: str) -> Path:
    """Where the further volume `name` is mounted here: by this service's mount
    table, else in VOLUMES."""
    own = mounts.own_places()
    return VOLUMES / name if own is None else Path(own[name])


def volumes() -> dict[str, tuple[Any, str | None]]:
    """The further volumes that bear a mark, or could not be asked, by name:
    (the mark, why not). Empty without further volumes, which asks nothing of
    any. With a mount table of its own this service has the volumes the table
    names; else every folder of VOLUMES is one."""
    own = mounts.own_places()
    try:
        every = sorted(os.listdir(VOLUMES) if own is None else own)
    except OSError:
        return {}
    found = {}
    for name in every:
        doc, why = look(place(name))
        if why != "":
            found[name] = (doc, why)
    return found


def ensure() -> None:
    """Right before a run deletes something: OSError where its storage's mark
    is not there. Nothing without a storage."""
    global _was_away
    if current is not None and (why := mark_fault(current)) is not None:
        _was_away = True
        raise OSError(errno.ENOTCONN, f"the storage {current.name} is away: {why}", current.root)


def wait_there() -> bool:
    """In a run's own process: wait while its storage is not there, and say
    whether it was away. Whoever watches the run ends it when that is too
    long (apart.GRACE_SECONDS)."""
    global _was_away
    away = False
    while current is not None and mark_fault(current) is not None:
        away = _was_away = True
        time.sleep(1)
    return away


# Whether the storage was away during this try of the run, as this process
# met it; and what its watcher, which met it, leaves in the run's temporary
# folder to say so.
_was_away = False
AWAY_NOTE = ".storage-was-away"


def try_begins() -> None:
    """In a run's own process, as it takes up its message: what was before
    says nothing of this try."""
    global _was_away
    _was_away = False
    with suppress(OSError):
        os.unlink(os.path.join(tempfile.gettempdir(), AWAY_NOTE))


def was_away() -> bool:
    """In a run's own process: whether its storage was away at a moment of
    this try, though it may be there now. Not where it was only slow: what
    waits for a share gets the file in the end."""
    return _was_away or os.path.exists(os.path.join(tempfile.gettempdir(), AWAY_NOTE))


def flush(folder: Path) -> None:
    """Every file and folder under `folder` on the disk, or an OSError: what
    a tool wrote may still fail after it ended. Only for a run on a storage,
    before it renames what it built into place."""
    if current is None:
        return

    def failed(e: OSError) -> None:
        raise e

    for path, _dirs, files in os.walk(folder, onerror=failed):
        for name in [*files, "."]:
            _sync(os.path.join(path, name))


def flush_names(*folders: Path) -> None:
    """The names each of `folders` holds on the disk, or an OSError: after a
    rename out of one or into one. Only for a run on a storage."""
    if current is not None:
        for folder in folders:
            _sync(folder)


def _sync(path: str | os.PathLike[str]) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
