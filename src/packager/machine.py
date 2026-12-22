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
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .katalog import Refused, Unavailable, Unrecorded

# A disk that ran full is full for every title while it has less than this
# free after the run's own files are gone. With more, the title was too big
# for it, and fails.
ROOM_BYTES = 10 * 1024 ** 3

_NO_ROOM = (os.strerror(errno.ENOSPC), os.strerror(errno.EDQUOT))
_NO_MEMORY = (errno.ENOMEM, errno.EAGAIN)


class NotReady(Unavailable):
    """This packager can't do any title's work now. `still` says why it can't
    yet, None once it can. `limited`: it may be this one title's doing (no
    memory), so it is not waited for for ever."""

    def __init__(self, reason: str, still: Callable[[], str | None] = lambda: None, *,
                 limited: bool = False) -> None:
        super().__init__(reason, limited=limited)
        self.still = still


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


def _unwritable(folders: Iterable[Path], room: int) -> str | None:
    """Why a run can't write what it builds in one of the folders; None when
    each takes a file and has `room` bytes free."""
    for folder in folders:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=folder, prefix=".packager-") as f:
                f.write(b"\0" * 65536)
                f.flush()
                os.fsync(f.fileno())      # where a network share says it is full
            if room and shutil.disk_usage(folder).free < room:
                return f"{os.strerror(errno.ENOSPC)}: {folder}"
        except OSError as e:
            return f"{e.strerror or type(e).__name__}: {folder}"
    return None


def check(error: BaseException | None, *folders: Path) -> None:
    """Raise NotReady where a run that ended with `error` (None: with a file
    that is not there) ended for the machine's sake. `folders`: where it
    writes, beside the temporary folder."""
    if error is not None and out_of_memory(error):
        raise NotReady("no memory", limited=True) from error
    for e in _chain(error):
        name = e.filename if isinstance(e, FileNotFoundError) else None
        if isinstance(name, str) and name and "/" not in name and shutil.which(name) is None:
            def missing(program: str = name) -> str | None:
                return None if shutil.which(program) else f"no program {program}"

            raise NotReady(f"no program {name}", missing) from error
    full = any(text in str(e) for e in _chain(error) for text in _NO_ROOM)
    where = (Path(tempfile.gettempdir()), *folders)

    def still() -> str | None:
        return _unwritable(where, ROOM_BYTES if full else 0)

    if (why := still()) is not None:
        raise NotReady(why, still) from error


@contextmanager
def checked(*folders: Path) -> Iterator[None]:
    """check() for an error that escapes a run outside its packaging."""
    try:
        yield
    except (Unavailable, Unrecorded, Refused):
        raise
    except Exception as e:
        check(e, *folders)
        raise
