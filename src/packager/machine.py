"""What fails a run and is no title's fault: a full disk, a share that can't
be written or is gone, a program missing from the image, no memory. Failing
the title for it would fail the next one as well, and so on to the end of the
queue. Its message waits instead (worker.Messages), and the work is taken up
again once the machine can do it.

A run's error alone does not say whose fault it is: one file may be
unreadable, one title too big for the disk. So the machine is asked, once
the run has cleaned up after itself (check)."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from . import storage
from .katalog import Refused, Unavailable, Unrecorded

# A disk that ran full is full for every title while it has less than this
# free after the run's own files are gone, or less than a twentieth of it
# where that is less: a small volume never has more. With more free, the
# title was too big for it, and fails.
ROOM_BYTES = 10 * 1024 ** 3
ROOM_SHARE = 20

_NO_ROOM = (os.strerror(errno.ENOSPC), os.strerror(errno.EDQUOT))
_NO_MEMORY = (errno.ENOMEM, errno.EAGAIN)
# A handle the share no longer knows, and a share whose server has gone.
_STALE = (errno.ESTALE, errno.ENOTCONN)
# The programs runs start. An error that names a file of another name, with no
# folder, is about a file: a removal names one so.
_PROGRAMS = ("ffmpeg", "ffprobe", "packager", "mkvmerge", "mkvextract")
# The answers of a storage that fails, and a tool's words for them.
STORAGE_ERRNOS = frozenset({errno.EIO, errno.ESTALE, errno.ENOTCONN, errno.ETIMEDOUT,
                            errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENETDOWN,
                            errno.ENETUNREACH, errno.ECONNRESET})
STORAGE_WORDS = tuple(os.strerror(n) for n in sorted(STORAGE_ERRNOS))


class NotReady(Unavailable):
    """This packager can't do any title's work now. `still` says why it can't
    yet, None once it can. `limited`: it may be this one title's doing (no
    memory), so it is not waited for for ever. `full`: a run filled the disk;
    one that does so again, with room before it, is too big for it. `moment`:
    a run met its share gone, and it is there again; that too is taken up
    again only so often. `slow`: a read ran out of its time; a run that makes
    it again takes as long, so it is taken up again only so often. `then`: a
    run that is over waits to record its result; it goes on from there, and no
    work is done again."""

    def __init__(self, reason: str, still: Callable[[], str | None] = lambda: None, *,
                 limited: bool = False, full: bool = False, moment: bool = False,
                 slow: bool = False) -> None:
        super().__init__(reason, limited=limited)
        self.still = still
        self.full = full
        self.moment = moment
        self.slow = slow
        self.then: Callable[[], object] | None = None


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def out_of_memory(error: BaseException) -> bool:
    return any(isinstance(e, MemoryError) or (isinstance(e, OSError) and e.errno in _NO_MEMORY)
               or (isinstance(e, RuntimeError) and "can't start new thread" in str(e))
               for e in _chain(error))


def storage_fails(path: Path) -> str | None:
    """Why the storage can't give the file at `path`, by a look of this
    process's own; None where it can, or where the answer is one about the
    file (not there, not allowed)."""
    try:
        with open(path, "rb") as f:
            f.read(1)
    except OSError as e:
        return f"{e.strerror}: {path}" if e.errno in STORAGE_ERRNOS else None
    return None


# What a tool says when a read of its own failed: the storage's words, and what
# ffmpeg says where it goes on after one and may end well with a part.
_READ_FAILED = (*STORAGE_WORDS, "Read error", "incomplete attachment")
# The lines in which a tool repeats what a file is called and says of itself.
_OF_THE_FILE = (" ", "\t", "Input #", "Output #")


def _text(said: object) -> str:
    return said.decode("utf-8", "replace") if isinstance(said, bytes) else str(said or "")


def run_tool(args: list[str], *, reads: Iterable[Path] = (),
             **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run(args, **kwargs), with the whole of what the tool says on
    stderr judged, whatever the run ends with: every run of a tool that reads a
    file is made here. One that says a read or a write of its failed raises
    NotReady, and nothing of the run is kept. `reads` are the files it reads:
    the wait goes on while one of them can't be read here either. mkvtoolnix
    says its errors on stdout, in lines of their own."""
    def judge(out: object, err: object) -> None:
        said = _text(err).splitlines()
        if Path(args[0]).name.startswith("mkv"):
            said += [line for line in _text(out).splitlines()
                     if line.startswith(("Error:", "Warning:"))]
        why = next((line.strip()[-300:] for line in said
                    if not line.startswith(_OF_THE_FILE)
                    and any(words in line for words in _READ_FAILED)), None)
        if why is None:
            return

        def still() -> str | None:
            return next((now for p in reads if (now := storage_fails(p))), None)

        raise NotReady(f"{Path(args[0]).name}: {why}", still, moment=True)

    try:
        result = subprocess.run(args, **kwargs)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        judge(e.stdout, e.stderr)
        raise
    judge(getattr(result, "stdout", None), getattr(result, "stderr", None))
    return result


class FolderMissing(FileNotFoundError):
    """A folder runs build under is not there, and may not be made."""


def make_folder(folder: Path) -> None:
    """Make a folder that runs build under, where it is not there yet: only
    where the folder above it is there and holds something. The mount point
    of a share that is gone is an empty folder, or none, and a folder made
    in it would pass for the share. Raises FolderMissing where it may not be
    made."""
    if folder.exists():
        return
    above = folder.parent
    if not above.exists() or not any(above.iterdir()):
        raise FolderMissing(errno.ENOENT, os.strerror(errno.ENOENT), str(folder))
    folder.mkdir(exist_ok=True)


def make_below(top: Path, folder: Path) -> None:
    """Make `folder`, and what is missing between it and `top`, one level at a
    time, and never `top` itself: a run whose `top` has gone ends there, as
    one whose disk went away."""
    for name in folder.relative_to(top).parts:
        top = top / name
        try:
            top.mkdir(exist_ok=True)
        except FileNotFoundError as e:       # the folder above went from under it
            raise FolderMissing(e.errno, e.strerror, str(top)) from e


def make_beside(held: Path, folder: Path) -> None:
    """Make `folder`, into which `held` is to be renamed, one level at a time
    below what the two paths share: only while that holds `held`. Each level
    is made in the folder opened before it, never by its path, so a share
    that goes after that look gets nothing made in its empty mount point:
    what is made is made on the share, or not at all. Raises FolderMissing
    where it may not be made; any other OSError names the whole path it was
    about, not the name in the folder opened before it."""
    top = Path(os.path.commonpath([held, folder]))
    at: int | None = None
    level = top
    try:
        at = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        level = held
        os.stat(held.relative_to(top), dir_fd=at, follow_symlinks=False)
        level = top
        for name in folder.relative_to(top).parts:
            level = level / name
            with suppress(FileExistsError):
                os.mkdir(name, dir_fd=at)
            below = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=at)
            os.close(at)
            at = below
    except FileNotFoundError as e:
        raise FolderMissing(e.errno, e.strerror, str(folder)) from e
    except OSError as e:
        raise OSError(e.errno, e.strerror, str(level)) from e
    finally:
        if at is not None:
            os.close(at)


def _unwritable(folders: Iterable[Path], room: int) -> str | None:
    """Why a run can't write what it builds in one of the folders; None when
    each takes a file and has `room` bytes free, or its share of a small
    disk. A folder that is not there is made as make_folder does."""
    for folder in folders:
        try:
            make_folder(folder)
            with tempfile.TemporaryFile(dir=folder, prefix=".packager-") as f:
                f.write(b"\0" * 65536)
                f.flush()
                os.fsync(f.fileno())      # where a network share says it is full
            if room:
                disk = shutil.disk_usage(folder)
                if disk.free < min(room, disk.total // ROOM_SHARE):
                    return f"{os.strerror(errno.ENOSPC)}: {folder}"
        except FolderMissing:
            return (f"folder missing: {folder} (check the mount: {folder.parent} is empty "
                    f"or not there)")
        except OSError as e:
            return f"{e.strerror or type(e).__name__}: {folder}"
    return None


def _lost(error: BaseException | None, folders: tuple[Path, ...]) -> str | None:
    """By which error a run met its share gone, where it takes files again by
    now: a folder that could not be made, a handle the share no longer knows,
    or a path that was not there and is now, or lies below where the run
    builds. None for any other path that is still not there: that file is
    missing."""
    for e in _chain(error):
        if not isinstance(e, OSError):
            continue
        if isinstance(e, FolderMissing) or e.errno in _STALE:
            return str(e)
        name = e.filename if e.errno == errno.ENOENT else None
        if isinstance(name, str) and (os.path.exists(name)
                                      or any(Path(name).is_relative_to(f) for f in folders)):
            return str(e)
    return None


def _on_temporary(error: BaseException | None) -> bool:
    """Whether the error names a file in the temporary folder, as the one it
    met or the one a tool wrote (`wrote`): its disk is no storage."""
    temporary = tempfile.gettempdir()
    for e in _chain(error):
        for name in (getattr(e, "wrote", None), getattr(e, "filename", None)):
            if isinstance(name, str) and Path(name).is_relative_to(temporary):
                return True
    return False


def _short_of_room() -> bool:
    """Whether the run's storage has too little free, by its own figures."""
    if storage.current is None:
        return False
    try:
        disk = shutil.disk_usage(storage.current.root)
    except OSError:                      # it says nothing
        return False
    return disk.free < min(ROOM_BYTES, disk.total // ROOM_SHARE)


def note_room(error: BaseException) -> None:
    """Keep with a run's error whether its storage was short of room, before
    what the run wrote is removed: afterwards there may be enough. Nothing
    with one storage."""
    if _short_of_room():
        error.no_room = True


def _check_storage(error: BaseException | None, full: bool, folders: tuple[Path, ...]) -> None:
    """What a run on a storage of several meets first: a storage that is not
    there is waited for (its watcher ends the run when that is too long), and
    a write it had no room for waits, whatever its other titles need. That is
    said only where the storage's own figures say it, when the run failed or
    now: an error that names no file may be another disk's, and a quota they
    don't show would be waited for without end."""
    if storage.wait_there():
        raise NotReady("the storage was away", moment=True) from error
    if _on_temporary(error):
        return
    if (full or _no_room_for(folders)) and (
            any(getattr(e, "no_room", False) for e in _chain(error)) or _short_of_room()):
        raise storage.NoRoom from error


def _no_room_for(folders: Iterable[Path]) -> bool:
    why = _unwritable(folders, 0)
    return why is not None and any(words in why for words in _NO_ROOM)


# What a tool says where a file was not there, or was kept from it.
_NOT_GIVEN = tuple(os.strerror(n) for n in (errno.ENOENT, errno.ENOTDIR, errno.EACCES,
                                            errno.EPERM))


def missed(what: str, said: str, *paths: Path) -> None:
    """On a storage of several, before something is left out of a package for
    a file that can't be read, or that a tool fails on, in its words `said`:
    NotReady where that was the storage's doing. It was away at some moment of
    the run (an empty mount answers "no such file" for every one), or the
    files at `paths` read now though the tool was not given one. Returns where
    it is the file's own."""
    if storage.current is None:
        return
    if storage.wait_there() or storage.was_away():
        raise NotReady(f"{what}: the storage was away", moment=True)
    if any(words in said for words in _NOT_GIVEN) and all(_reads(p) for p in paths):
        raise NotReady(f"{what}: {said.strip()[-300:]}: it reads now", moment=True)


def _reads(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.read(1)
    except OSError:
        return False
    return True


def check(error: BaseException | None, *folders: Path,
          back: Callable[[], bool] = lambda: False) -> None:
    """Raise NotReady where a run that ended with `error` (None: with a file
    that is not there, which `back` looks for again) ended for the machine's
    sake. `folders`: where it writes, beside the temporary folder."""
    if error is not None and out_of_memory(error):
        raise NotReady("no memory", limited=True) from error
    for e in _chain(error):
        name = e.filename if isinstance(e, FileNotFoundError) else None
        if isinstance(name, str) and name in _PROGRAMS and shutil.which(name) is None:
            def missing(program: str = name) -> str | None:
                return None if shutil.which(program) else f"no program {program}"

            raise NotReady(f"no program {name}", missing) from error
    full = any(text in str(e) for e in _chain(error) for text in _NO_ROOM)
    if storage.current is not None:
        _check_storage(error, full, folders)

    def still() -> str | None:
        try:
            temporary = Path(tempfile.gettempdir())
        except OSError as e:              # none of its candidates takes a file
            return e.strerror or type(e).__name__
        if storage.current is None:
            return _unwritable((temporary, *folders), ROOM_BYTES if full else 0)
        # What the storage has room for is asked already (_check_storage): a
        # write it still refuses is over a quota, and that fails the title.
        return _unwritable((temporary,), ROOM_BYTES if full else 0) or (
            None if _no_room_for(folders) else _unwritable(folders, 0))

    if (why := still()) is not None:
        raise NotReady(why, still, full=full) from error
    # The folders take a file now. The run may still have met them gone.
    why = "a file that was not there is there now" if back() else _lost(error, folders)
    if why is not None:
        raise NotReady(why, still, moment=True) from error


@contextmanager
def checked(*folders: Path) -> Iterator[None]:
    """check() for an error that escapes a run outside its packaging."""
    try:
        yield
    except (Unavailable, Unrecorded, Refused, storage.Waits, storage.NoRoom):
        raise
    except Exception as e:
        check(e, *folders)
        raise
